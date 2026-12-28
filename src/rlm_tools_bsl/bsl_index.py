"""BSL Method Index — SQLite-based pre-index of procedures, functions, and call graph.

Provides fast lookup of all methods across a 1C/BSL codebase without full file scans.
The index is stored on disk and supports incremental updates.
"""

from __future__ import annotations

import bisect
import contextlib
import errno
import functools
import hashlib
import itertools
import json
import logging
import operator
import os
import pickle
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from bisect import insort
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from pathlib import Path
from collections.abc import Callable, Iterable, Iterator
from typing import NamedTuple
from urllib.parse import quote

from rlm_tools_bsl._git_process import run_git
from rlm_tools_bsl._index_snapshot import load_snapshot, remove_snapshot
from rlm_tools_bsl._index_workers import (
    IndexTaskPool,
    ResultSpool,
    bsl_batches,
    in_index_worker,
    resolve_index_workers,
)
from rlm_tools_bsl.bsl_knowledge import (
    BSL_PATTERNS,
    _merge_proc_continuations_with_mask,
    _split_params,
    mask_comments_and_strings,
)
from rlm_tools_bsl.cache import _paths_hash
from rlm_tools_bsl.format_detector import BslFileInfo, parse_bsl_path
from rlm_tools_bsl.bsl_xml_parsers import (
    CATEGORY_TO_REF_HEAD as _CATEGORY_TO_REF_HEAD,
    _CODE_MANAGER_COLLECTIONS,
    _CODE_METADATA_COLLECTIONS,
    _CODE_QUERY_COLLECTIONS,
    _RU_META_FORMS,
    _RU_REFTYPE_TO_CANONICAL,
    _STANDARD_FORM_NAMES,
    canonicalize_type_ref,
    classify_subscription_row,
    normalize_type_string,
    normalize_used_in,
)

logger = logging.getLogger(__name__)

# Sentinel для кешей, где None — ЗНАЧИМОЕ значение («раскрыть нечем»), а не «нет в кеше».
_UNSET = object()


def _json_list(raw) -> list[str]:
    """JSON-массив строк из колонки; битое/пустое значение — пустой список."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [str(x) for x in parsed] if isinstance(parsed, list) else []


_ES_COLUMNS = "name, synonym, event, handler_module, handler_procedure, source_types, source_count, file"


def _ES_SELECT_SQL(has_v16: bool) -> str:  # noqa: N802 — имя-константа по смыслу
    """SELECT подписок, гейтованный по поколению индекса.

    На v15-базе колонки ``source_type_sets`` НЕТ, и безусловный SELECT дал бы
    ``OperationalError``, который ``@_transient_safe`` деградирует в ``None``, —
    то есть ВЕСЬ домен подписок молча ушёл бы в живой XML-разбор ещё до
    пересборки. Гейт читается однократной пробой при открытии ридера.
    """
    extra = ", source_type_sets" if has_v16 else ""
    return f"SELECT {_ES_COLUMNS}{extra} FROM event_subscriptions"  # noqa: S608


_MOVEMENTS_COLUMNS = "register_name, source, file"


def _MOVEMENTS_SELECT_SQL(has_v16: bool, by_column: str) -> str:  # noqa: N802 — имя-константа по смыслу
    """SELECT движений, гейтованный по поколению индекса (см. ``_ES_SELECT_SQL``)."""
    extra = ", evidence, kind" if has_v16 else ""
    return (
        f"SELECT DISTINCT {_MOVEMENTS_COLUMNS}{extra} "  # noqa: S608
        f"FROM register_movements WHERE {by_column} = ? COLLATE NOCASE"
    )


def _row_opt(row, column: str):
    """Значение колонки, которой на v15-выборке нет вовсе."""
    try:
        return row[column]
    except (IndexError, KeyError):
        return None


def _row_type_sets(row) -> list[str]:
    """``source_type_sets`` строки; на v15-выборке колонки нет вовсе."""
    try:
        raw = row["source_type_sets"]
    except (IndexError, KeyError):
        return []
    return _json_list(raw)


BUILDER_VERSION = 19

# Недостачи индекса ПРЕЖНЕГО поколения по сравнению с текущим — одна строка на бамп.
# rlm_start склеивает тексты всех строк с порогом выше версии индекса. Последняя строка
# обязана нести порог == BUILDER_VERSION (тест), иначе бамп молча выдаст старый текст.
OLD_INDEX_GAPS: tuple[tuple[int, str], ...] = (
    (15, "в нем есть объявления и движения, взятые из комментариев и строковых литералов"),
    (16, "в нем нет таблиц объявленного состава: find_templates недоступен, find_common_modules идет живым сканом"),
    (
        17,
        "граф вызовов не видит вызовов через коллекцию менеджера (Справочники.X.Метод), запусков по имени "
        "(ФоновыеЗадания.Выполнить, ДлительныеОперации) и вызовов из кода расширений, основной слой "
        "find_unresolved_calls недоступен; также нет длинных сигнатур, шапок под лицензией "
        "и типов параметров команд объектов EDT",
    ),
    (
        18,
        "в нем нет перехватов событий и команд форм расширений через callType, реквизитов и ссылок описателей "
        "вне шести категорий и объектов выгрузки Конфигуратора без каталога, ссылок из форм и текстов их "
        "запросов, журналов, критериев отбора, связующих свойств, подписок на определяемый тип, команд объектов "
        "и типов-наборов выгрузки Конфигуратора; find_code_usages не видит Метаданные.<Коллекция>.X, путей форм и члена менеджера; "
        "вызов, разорванный переносом строки или пробелом, записан голым; нет движений таблиц БГУ и делегата "
        "модуля объекта, состояния регламентных заданий EDT и объектов без синонима",
    ),
    (
        19,
        "в нем нет ссылок на объекты общих картинок, элементов стиля, общих макетов, XDTO-пакетов, параметров "
        "сеанса, сервисов и прочих видов вне графа, ссылок состава общих реквизитов и запросов макетов СКД; "
        "состав ФО и права ролей записаны по путям членов, а не по объекту",
    ),
)


_active_locks: dict[str, "_BuildLock"] = {}
# Guards check/register/release on _active_locks against a TOCTOU race between two
# threads (latent I3): the owner/depth check + OS-lock + registration must be atomic.
# The OS lock is ALWAYS non-blocking (LK_NBLCK / LOCK_NB), so it is safe to take it
# under this threading lock — RULE: never call a *blocking* OS-lock under _active_locks_lock.
_active_locks_lock = threading.Lock()


class _BuildLock:
    """Exclusive file lock for index build/update.

    Uses OS-level file locking (fcntl on Unix, msvcrt on Windows) which is
    automatically released when the process dies. Reentrant **only within the same
    thread** (sequential build+update, and the nested ``_update_locked → self.build()``
    recovery): a different thread of the same process gets ``RuntimeError`` (like the
    cross-process case) — silent reentry would let two threads DROP/CREATE the same
    in-place DB concurrently. Reentry is tracked via owner-thread-id + depth on a
    shared owner record; the OS lock and lock-file are released only at ``depth == 0``.
    """

    def __init__(self, db_path: Path):
        self.lock_path = db_path.with_suffix(".lock")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fd: int | None = None
        self._key = str(self.lock_path)
        self._owner_tid: int | None = None
        self._depth = 0
        self._acquired = False

    def acquire(self) -> None:
        """Acquire exclusive lock. RuntimeError if held by another process OR thread."""
        tid = threading.get_ident()
        with _active_locks_lock:
            existing = _active_locks.get(self._key)
            if existing is not None:
                # Already held in this process. Reentry allowed ONLY for the same thread.
                if existing._owner_tid != tid:
                    raise RuntimeError(f"Index build already in progress in another thread (lock: {self.lock_path}).")
                existing._depth += 1
                self._acquired = True
                return

            # New acquisition — take the non-blocking OS lock under the threading lock.
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, IOError):
                os.close(fd)
                raise RuntimeError(
                    f"Index build already in progress (lock: {self.lock_path}). "
                    "Wait for it to finish or remove the lock file manually."
                )
            self._fd = fd
            self._owner_tid = tid
            self._depth = 1
            self._acquired = True
            _active_locks[self._key] = self

    def release(self) -> None:
        """Release one acquisition level. OS-unlock + lock-file unlink only at depth 0."""
        with _active_locks_lock:
            if not self._acquired:
                return
            self._acquired = False
            owner = _active_locks.get(self._key)
            if owner is None:
                return
            owner._depth -= 1
            if owner._depth > 0:
                return
            # depth == 0 → fully release the OS lock and unregister.
            _active_locks.pop(self._key, None)
            fd = owner._fd
            owner._fd = None
            owner._owner_tid = None
            if fd is not None:
                try:
                    if os.name == "nt":
                        import msvcrt

                        try:
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            try:
                owner.lock_path.unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Regex patterns copied from bsl_helpers._parse_procedures
# (autonomous — no runtime import from bsl_helpers)
# ---------------------------------------------------------------------------
_PROC_DEF_RE = re.compile(BSL_PATTERNS["procedure_def"], re.IGNORECASE)
_PROC_END_RE = re.compile(BSL_PATTERNS["procedure_end"], re.IGNORECASE)

# Call-extraction patterns
_QUALIFIED_CALL_RE = re.compile(r"(\w+)\.(\w+)\s*\(")
_SIMPLE_CALL_RE = re.compile(r"(\w+)\s*\(")

# v17: коллекция менеджеров → категория-папка модуля менеджера (RU и EN множественное
# число, casefold). Вторую карту имён не заводить: источник — _RU_META_FORMS.
_CALL_MANAGER_COLLECTIONS: dict[str, str] = {
    forms[k].casefold(): forms["en_plural"]
    for forms in _RU_META_FORMS.values()
    for k in ("ru_plural", "en_plural")
    if forms.get(k) and forms.get("en_plural")
}
# Коллекция.X.Метод( — голова цепочки обязана быть коллекцией: (?<![\w.]) отсекает
# соседнюю точку, а точку через пробельные символы (Метаданные. Справочники.X.М()) —
# _is_chain_member по полной маске тела.
_MANAGER_CALL_RE = re.compile(
    r"(?<![\w.])("
    + "|".join(sorted(map(re.escape, _CALL_MANAGER_COLLECTIONS), key=len, reverse=True))
    + r")\.(\w+)\.(\w+)\s*\(",
    re.IGNORECASE,
)


def _is_chain_member(code: str, pos: int) -> bool:
    """Перед идентификатором на ``pos`` стоит точка (пробельные символы пропускаются)."""
    j = pos - 1
    while j >= 0 and code[j].isspace():
        j -= 1
    return j >= 0 and code[j] == "."


def _is_chain_member_in_lines(masked: list[str], idx: int, pos: int) -> bool:
    """``_is_chain_member`` по списку строк маски без склейки тела в одну строку.

    Идёт назад от ``pos`` строки ``idx``; на начале строки переходит к концу предыдущей
    (перевод строки — пробельный символ). Маска гасит комментарии пробелами, поэтому
    точка цепочки находится и через строку-комментарий и пустую строку."""
    code = masked[idx]
    j = pos - 1
    while True:
        while j >= 0 and code[j].isspace():
            j -= 1
        if j >= 0:
            return code[j] == "."
        idx -= 1
        if idx < 0:
            return False
        code = masked[idx]
        j = len(code) - 1


# Reverse code-usage extraction (v1.14.0, metadata_code_usages):
#   _CODE_MANAGER_RE — v1.47.0 (прежде `_CODE_DOTTED_RE`, пара `X.Y`): manager collection
#                     access `Документы.X[.Член]` on *stripped* code (no strings/comments).
#   _CODE_PATH_RE   — a 2- or 3-segment dotted path, applied to the *contents*
#                     of string literals to catch reference types and query
#                     metadata paths (incl. an optional tabular-section segment).
_CODE_PATH_RE = re.compile(r"(\w+)\.(\w+)(?:\.(\w+))?")
# v1.47.0: менеджер с членом — `Документы.X[.Член]`, пробелы вокруг точек допустимы; `member` — идентификатор после
# `X.` (метод, свойство, значение перечисления, предопределённый). Голова с точкой слева — член цепочки, а не
# коллекция (`Форма.Объект.Отчеты.Количество()`: `Отчеты` — табличная часть); через пробел после точки — та же
# проверка `_is_chain_member`. Ретроспективная проверка `(?<![\w.])` ещё и вдвое удешевляет поиск против прежней
# пары `(\w+)\.(\w+)`: старт внутри слова отсекается сразу (замер на 155 тыс. строк кода — 0,31 с против 0,53 с).
_CODE_MANAGER_RE = re.compile(r"(?<![\w.])(\w+)\s*\.\s*(\w+)(?:\s*\.\s*(\w+))?")
# v1.47.0: `Метаданные.<Коллекция>.X[.Член]` / `Metadata.<Collection>.X[.Member]` по коду — то же совпадение
# `_CODE_MANAGER_RE` (голова — `Метаданные`/`Metadata` в любом регистре, как и имя коллекции; отдельный проход
# регуляркой не нужен), член — сегмент после `X`. Поиск построчный, как у менеджера: перенос строки внутри такого
# обращения (по одному на крупных ERP-конфигурациях) не поддерживается.
# v1.47.0: у обоих видов `X` со скобкой сразу следом — вызов, а не объект: ни менеджер объекта, ни объект метаданных
# не вызываются. Это метод коллекции (`Метаданные.Справочники.Найти(Имя)`, `ПланыОбмена.ГлавныйУзел()`,
# `Справочники.ТипВсеСсылки()`, `Константы.СоздатьНабор()`) либо метод переменной с именем коллекции
# (`Документы.Добавить(Док)`); прежде такие вызовы давали строки несуществующих объектов (`Catalog.Найти`,
# `ExchangePlan.ГлавныйУзел`) — на конфигурации документооборота четверть строк `metadata`. Перепись семи выгрузок:
# у `manager` существующий объект со скобкой сразу следом — 0 из ~770 тыс. совпадений; без скобки это свойство.
_CODE_METADATA_HEADS: frozenset[str] = frozenset({"метаданные", "metadata"})
_CODE_MEMBER_AFTER_RE = re.compile(r"\s*\.\s*(\w+)")
# v1.47.0: имя формы — сегмент после `<Вид>.X.Форма` в пути литерала.
_CODE_FORM_NAME_AFTER_RE = re.compile(r"\.(\w+)")
_CODE_FORM_SEGMENTS: frozenset[str] = frozenset({"форма", "form"})


def _literal_form_member(segment: str | None, content: str, end: int) -> str | None:
    """Путь формы в литерале (v1.47.0) — имя формы для ``member``, иначе ``None`` (путь не формы).

    ``<Вид>.X.Форма.<Имя>`` → ``<Имя>``; ``<Вид>.X.Форма`` в конце пути (форма по умолчанию обработки и отчёта) →
    ``Форма``; ``<Вид>.X.<Стандартная>`` (`_STANDARD_FORM_NAMES`) → её имя. ``end`` — конец трёхсегментного
    совпадения: четвёртый сегмент читается только у формы, прочие пути режутся на трёх, как прежде."""
    if not segment:
        return None
    folded = segment.casefold()
    if folded in _CODE_FORM_SEGMENTS:
        name = _CODE_FORM_NAME_AFTER_RE.match(content, end)
        return name.group(1) if name else segment
    return segment if folded in _STANDARD_FORM_NAMES else None


# BSL keywords to exclude from call graph
_BSL_KEYWORDS: frozenset[str] = frozenset(
    {
        # Russian
        "Если",
        "Тогда",
        "Иначе",
        "ИначеЕсли",
        "КонецЕсли",
        "Пока",
        "Для",
        "Каждого",
        "Цикл",
        "КонецЦикла",
        "Возврат",
        "Новый",
        "Тип",
        "ТипЗнч",
        "Знач",
        "Перем",
        "Попытка",
        "Исключение",
        "КонецПопытки",
        "Выполнить",
        "НЕ",
        "И",
        "ИЛИ",
        "Процедура",
        "Функция",
        "КонецПроцедуры",
        "КонецФункции",
        # English
        "If",
        "Then",
        "Else",
        "ElsIf",
        "EndIf",
        "While",
        "For",
        "Each",
        "Do",
        "EndDo",
        "Return",
        "New",
        "Type",
        "TypeOf",
        "Val",
        "Var",
        "Try",
        "Except",
        "EndTry",
        "Execute",
        "NOT",
        "AND",
        "OR",
        "Procedure",
        "Function",
        "EndProcedure",
        "EndFunction",
    }
)

# Case-insensitive set for fast lookup
_BSL_KEYWORDS_LOWER: frozenset[str] = frozenset(k.lower() for k in _BSL_KEYWORDS)


# Reserved 1C PLATFORM globals — dropped ONLY from bare (unqualified) call edges.
# A bare ``Сообщить(`` / ``НСтр(`` / ``Новый Структура(`` is always the platform
# global/type, never a real call target → those rows are permanently unresolved
# noise (~27% of the whole ``calls`` table on real configs). NOT applied to the
# qualified ``Модуль.Метод(`` branch — a same-named CommonModule export could be
# real, so qualified edges are left untouched.
#
# Validated against real indexes (multiple ERP / документооборот / БГУ configs):
# every name here has ZERO resolved edges (oracle: ``removed_resolved == 0`` on
# every validated config). The following look platform-ish but are REAL user methods in some
# production config (the resolver bound a bare call to a same-named user method)
# and are DELIBERATELY EXCLUDED — never add them: ЗакрытьФорму,
# ПолеКомпоновкиДанных, ТаблицаЗначений, УникальныйИдентификатор, Массив, and
# Квартал (shadowed by a real user method in a БГУ "бюджетный учёт" config — the
# extraction filter runs BEFORE resolution, so keeping it would drop those edges).
# Source of truth = this frozenset +
# ``tests/test_calls_noise_filter.py::test_curated_set_guard``; re-validation =
# the opt-in oracle test (skipped without RLM_VALIDATION_INDEXES).
_BSL_GLOBAL_FUNCS_LOWER: frozenset[str] = frozenset(
    k.casefold()
    for k in {
        # --- strings ---
        "Сообщить",
        "Формат",
        "НСтр",
        "СтрШаблон",
        "СтрНайти",
        "СтрЗаменить",
        "СтрДлина",
        "СтрРазделить",
        "СтрСоединить",
        "СтрЧислоСтрок",
        "СтрЧислоВхождений",
        "СтрПолучитьСтроку",
        "СтрНачинаетсяС",
        "СтрЗаканчиваетсяС",
        "СтрСравнить",
        "ВРег",
        "НРег",
        "ТРег",
        "СокрЛ",
        "СокрП",
        "СокрЛП",
        "Лев",
        "Прав",
        "Сред",
        "Символ",
        "КодСимвола",
        "ПустаяСтрока",
        # --- dates ---
        "ТекущаяДата",
        "ТекущаяДатаСеанса",
        "Год",
        "Месяц",
        "День",
        "Час",
        "Минута",
        "Секунда",
        "ДеньНедели",
        "ДобавитьМесяц",
        "НачалоГода",
        "КонецГода",
        "НачалоКвартала",
        "КонецКвартала",
        "НачалоМесяца",
        "КонецМесяца",
        "НачалоДня",
        "КонецДня",
        "НачалоНедели",
        "КонецНедели",
        # --- math ---
        "Цел",
        "Окр",
        "Макс",
        "Мин",
        "Abs",
        "Pow",
        "Sqrt",
        "Exp",
        # --- types / values ---
        "ТипЗнч",
        "ЗначениеЗаполнено",
        "ЕстьNull",
        "ПредопределенноеЗначение",
        # --- type casts ---
        "Строка",
        "Число",
        "Дата",
        "Булево",
        # --- reserved types (only ever `Новый X(`) ---
        "Структура",
        "Соответствие",
        "СписокЗначений",
        "Запрос",
        "СхемаЗапроса",
        "ОписаниеОповещения",
        "ОписаниеТипов",
        "КвалификаторыСтроки",
        "КвалификаторыЧисла",
        "ХранилищеЗначения",
        "Цвет",
        # --- transactions / locks ---
        "НачатьТранзакцию",
        "ЗафиксироватьТранзакцию",
        "ОтменитьТранзакцию",
        "ТранзакцияАктивна",
        "ЗаблокироватьДанныеДляРедактирования",
        # --- forms / messages / options / privileges / temp storage ---
        "ОткрытьФорму",
        "ПолучитьФорму",
        "ЗаполнитьЗначенияСвойств",
        "ВыполнитьОбработкуОповещения",
        "ПолучитьФункциональнуюОпцию",
        "ПоказатьВопрос",
        "ПоказатьПредупреждение",
        "ПоказатьОповещениеПользователя",
        "Вопрос",
        "Предупреждение",
        "ОповеститьОбИзменении",
        "УстановитьПривилегированныйРежим",
        "ПривилегированныйРежим",
        "ПоместитьВоВременноеХранилище",
        "ПолучитьИзВременногоХранилища",
        "УдалитьИзВременногоХранилища",
        "ИнформацияОбОшибке",
        "Состояние",
        "ПравоДоступа",
        "ПодключитьОбработчикОжидания",
        "ЗначениеВДанныеФормы",
        "КопироватьДанныеФормы",
        "РеквизитФормыВЗначение",
        "ЗаписьЖурналаРегистрации",
        "Оповестить",
        "ОчиститьСообщения",
    }
)

# ---------------------------------------------------------------------------
# v17: платформенные методы МЕНЕДЖЕРОВ объектов (белый список аудита адресатов)
# ---------------------------------------------------------------------------
# Состав категории — синтакс-помощник платформы 8.3: страница «<Вид>Менеджер.<Имя>» менеджера ЭТОГО
# вида (русские и английские имена), плюс имена, которые код сверенных конфигураций вызывает у
# менеджеров категории без определения в модуле менеджера: ПолучитьИмяПредопределенного синтакс-помощник
# не называет, вызовы встречены у справочников и планов видов характеристик. У видов состав разный:
# метод менеджера другого вида (СоздатьЭлемент у плана счетов, итоги у регистра расчета) у этого
# менеджера отсутствует, и его вызов — настоящий method_missing. Ошибка опасна в обе стороны:
# пропущенное имя дает ложный method_missing, лишнее прячет настоящий; тесты сверяют обе стороны.
_REF_MANAGER_BASE = (
    "ПустаяСсылка",
    "ПолучитьСсылку",
    "Выбрать",
    "ВыбратьПоСсылкам",
    "НайтиПоРеквизиту",
    "ПолучитьФорму",
    "ПолучитьФормуСписка",
    "ПолучитьФормуВыбора",
    "ПолучитьДанныеВыбора",
    "EmptyRef",
    "GetRef",
    "Select",
    "SelectByRefs",
    "FindByAttribute",
    "GetForm",
    "GetListForm",
    "GetChoiceForm",
    "GetChoiceData",
)
# У менеджера плана видов расчета ПолучитьМакет нет — поэтому отдельно от _REF_MANAGER_BASE.
_TEMPLATE = ("ПолучитьМакет", "GetTemplate")
_PREDEFINED_DATA = (
    "ПолучитьИнициализациюПредопределенныхДанных",
    "УстановитьИнициализациюПредопределенныхДанных",
    "ПолучитьОбновлениеПредопределенныхДанных",
    "УстановитьОбновлениеПредопределенныхДанных",
    "GetPredefinedDataInitialization",
    "SetPredefinedDataInitialization",
    "GetPredefinedDataUpdate",
    "SetPredefinedDataUpdate",
)
_CODE_NAME = ("НайтиПоКоду", "НайтиПоНаименованию", "FindByCode", "FindByDescription")
# Иерархия элементов и групп — только справочник и план видов характеристик.
_HIERARCHY = (
    "СоздатьЭлемент",
    "СоздатьГруппу",
    "ВыбратьИерархически",
    "ПолучитьФормуНовогоЭлемента",
    "ПолучитьФормуНовойГруппы",
    "ПолучитьФормуВыбораГруппы",
    "CreateItem",
    "CreateFolder",
    "SelectHierarchically",
    "GetNewItemForm",
    "GetNewFolderForm",
    "GetFolderChoiceForm",
)
# Итоги регистров накопления и бухгалтерии. Английское имя ПолучитьМаксимальныйПериодРассчитанныхИтогов
# у этих видов разное (GetMaxTotalsPeriod / GetTotalsPeriod) — оно в строке вида.
_TOTALS = (
    "ПересчитатьИтоги",
    "ПересчитатьТекущиеИтоги",
    "ПересчитатьИтогиЗаПериод",
    "УстановитьИспользованиеИтогов",
    "ПолучитьИспользованиеИтогов",
    "УстановитьИспользованиеТекущихИтогов",
    "ПолучитьИспользованиеТекущихИтогов",
    "ПолучитьМаксимальныйПериодРассчитанныхИтогов",
    "УстановитьМаксимальныйПериодРассчитанныхИтогов",
    "ПолучитьМинимальныйПериодРассчитанныхИтогов",
    "УстановитьМинимальныйПериодРассчитанныхИтогов",
    "УстановитьМинимальныйИМаксимальныйПериодыРассчитанныхИтогов",
    "ПолучитьРежимРазделенияИтогов",
    "УстановитьРежимРазделенияИтогов",
    "RecalcTotals",
    "SetTotalsUsing",
    "GetTotalsUsing",
    "RecalcTotalsForPeriod",
    "RecalcPresentTotals",
    "GetPresentTotalsUsing",
    "SetPresentTotalsUsing",
    "SetMaxTotalsPeriod",
    "GetMinTotalsPeriod",
    "SetMinTotalsPeriod",
    "SetMinAndMaxTotalsPeriods",
    "GetTotalsSplittingMode",
    "SetTotalsSplittingMode",
)
_REGISTER_BASE = (
    "СоздатьНаборЗаписей",
    "Выбрать",
    "ВыбратьПоРегистратору",
    "ПолучитьФорму",
    "ПолучитьФормуСписка",
    "ПолучитьМакет",
    "СоздатьКлючЗаписи",
    "CreateRecordSet",
    "Select",
    "SelectByRecorder",
    "GetForm",
    "GetListForm",
    "GetTemplate",
    "CreateRecordKey",
)
_AGGREGATES = (
    "ПолучитьРежимАгрегатов",
    "УстановитьРежимАгрегатов",
    "ПолучитьИспользованиеАгрегатов",
    "УстановитьИспользованиеАгрегатов",
    "ОбновитьАгрегаты",
    "ПерестроитьИспользованиеАгрегатов",
    "ОчиститьАгрегаты",
    "ПолучитьАгрегаты",
    "АгрегатыЗаполнены",
    "ОпределитьОптимальныеАгрегаты",
    "AggregatesIsFilled",
    "UpdateAggregates",
    "DetermineOptimalAggregates",
    "ClearAggregates",
    "RebuildAggregatesUsing",
    "GetAggregates",
    "GetAggregatesUsing",
    "SetAggregatesUsing",
    "GetAggregatesMode",
    "SetAggregatesMode",
)
_FORMS_TEMPLATE = ("ПолучитьФорму", "ПолучитьМакет", "GetForm", "GetTemplate")


def _cf(*groups) -> frozenset[str]:
    return frozenset(n.casefold() for g in groups for n in g)


# Платформенные методы МЕНЕДЖЕРА объекта по категории (casefold). Нужны только аудиту
# find_unresolved_calls: метод, которого нет в модуле менеджера и нет здесь, — кандидат в дефект.
PLATFORM_MANAGER_METHODS: dict[str, frozenset[str]] = {
    "Catalogs": _cf(
        _REF_MANAGER_BASE, _TEMPLATE, _PREDEFINED_DATA, _CODE_NAME, _HIERARCHY, ("ПолучитьИмяПредопределенного",)
    ),
    "ChartsOfCharacteristicTypes": _cf(
        _REF_MANAGER_BASE, _TEMPLATE, _PREDEFINED_DATA, _CODE_NAME, _HIERARCHY, ("ПолучитьИмяПредопределенного",)
    ),
    "ChartsOfAccounts": _cf(
        _REF_MANAGER_BASE,
        _TEMPLATE,
        _PREDEFINED_DATA,
        _CODE_NAME,
        ("ВыбратьИерархически", "SelectHierarchically", "СоздатьСчет", "CreateAccount"),
        ("ПолучитьФормуНовогоСчета", "GetNewAccountForm"),
    ),
    "ChartsOfCalculationTypes": _cf(
        _REF_MANAGER_BASE,
        _PREDEFINED_DATA,
        _CODE_NAME,
        ("СоздатьВидРасчета", "CreateCalculationType", "ПолучитьФормуНовогоВидаРасчета", "GetNewCalculationTypeForm"),
    ),
    "ExchangePlans": _cf(
        _REF_MANAGER_BASE,
        _TEMPLATE,
        _CODE_NAME,
        ("СоздатьУзел", "ЭтотУзел", "CreateNode", "ThisNode", "ПолучитьФормуНовогоУзла", "GetNewNodeForm"),
    ),
    "Documents": _cf(
        _REF_MANAGER_BASE,
        _TEMPLATE,
        (
            "СоздатьДокумент",
            "НайтиПоНомеру",
            "ПолучитьФормуНовогоДокумента",
            "CreateDocument",
            "FindByNumber",
            "GetNewDocumentForm",
        ),
    ),
    "BusinessProcesses": _cf(
        _REF_MANAGER_BASE,
        _TEMPLATE,
        (
            "СоздатьБизнесПроцесс",
            "НайтиПоНомеру",
            "ПолучитьФормуНовогоБизнесПроцесса",
            "CreateBusinessProcess",
            "FindByNumber",
            "GetNewBusinessProcessForm",
            "ПолучитьКартуМаршрута",
            "GetFlowchart",
            "ПустаяСсылкаНаТочкуМаршрута",
            "EmptyRoutePointRef",
        ),
    ),
    "Tasks": _cf(
        _REF_MANAGER_BASE,
        _TEMPLATE,
        (
            "СоздатьЗадачу",
            "НайтиПоНомеру",
            "НайтиПоНаименованию",
            "ПолучитьФормуНовойЗадачи",
            "CreateTask",
            "FindByNumber",
            "FindByDescription",
            "GetNewTaskForm",
        ),
    ),
    "Enums": _cf(
        (
            "ПустаяСсылка",
            "Индекс",
            "Количество",
            "Получить",
            "ПолучитьМакет",
            "ПолучитьДанныеВыбора",
            "ПолучитьФорму",
            "ПолучитьФормуСписка",
            "ПолучитьФормуВыбора",
            "EmptyRef",
            "IndexOf",
            "Count",
            "Get",
            "GetTemplate",
            "GetChoiceData",
            "GetForm",
            "GetChoiceForm",
            "GetListForm",
        )
    ),
    "Constants": _cf(
        (
            "Получить",
            "Установить",
            "СоздатьМенеджерЗначения",
            "СоздатьКлючЗначения",
            "Get",
            "Set",
            "CreateValueManager",
            "CreateValueKey",
        )
    ),
    "Reports": _cf(_FORMS_TEMPLATE, ("Создать", "Create")),
    "DataProcessors": _cf(_FORMS_TEMPLATE, ("Создать", "Create")),
    "InformationRegisters": _cf(
        _REGISTER_BASE,
        (
            "СоздатьМенеджерЗаписи",
            "ПустойКлюч",
            "Получить",
            "ПолучитьПервое",
            "ПолучитьПоследнее",
            "СрезПервых",
            "СрезПоследних",
            "ПолучитьФормуРедактированияЗаписи",
            "ПересчитатьИтоги",
            "ПолучитьИспользованиеИтогов",
            "УстановитьИспользованиеИтогов",
            "CreateRecordManager",
            "EmptyKey",
            "Get",
            "GetFirst",
            "GetLast",
            "SliceFirst",
            "SliceLast",
            "GetRecordEditingForm",
            "RecalcTotals",
            "GetTotalsUsing",
            "SetTotalsUsing",
        ),
    ),
    "AccumulationRegisters": _cf(
        _REGISTER_BASE,
        _TOTALS,
        ("GetMaxTotalsPeriod",),
        _AGGREGATES,
        ("Остатки", "Обороты", "Balance", "Turnovers"),
    ),
    "AccountingRegisters": _cf(
        _REGISTER_BASE,
        _TOTALS,
        ("GetTotalsPeriod",),
        ("Остатки", "Обороты", "ОборотыДтКт", "Balance", "Turnovers", "DrCrTurnovers"),
    ),
    "CalculationRegisters": _cf(
        _REGISTER_BASE, ("ПолучитьБазу", "GetBase", "ПолучитьДанныеГрафика", "GetScheduleData")
    ),
}


# ---------------------------------------------------------------------------
# Call-graph resolution helpers (v1.16.0)
# ---------------------------------------------------------------------------
def _make_callee_key(rel_path: str, method_name: str) -> str:
    """Build the stable resolved-target key for a call edge.

    Key = ``"<rel_path>::<casefold(method_name)>"`` with the path separator
    normalized to ``/``. ``rel_path`` is UNIQUE in ``modules`` and survives a
    rebuild / rowid re-creation, so the key stays valid after an incremental
    update (unlike a ``methods.id`` rowid, which is re-issued for changed
    modules). The SAME helper is used on build-time (resolver) and query-time
    (target resolution in ``IndexReader.get_callers``) so keys match byte-for-byte.
    """
    norm_path = rel_path.replace("\\", "/")
    return f"{norm_path}::{method_name.casefold()}"


def _build_common_exported(conn: sqlite3.Connection) -> dict[tuple[str, str], str | None]:
    """``(object_name_cf, method_cf) -> rel_path | None`` (None = ambiguous).

    The DB-wide lookup for resolving qualified ``A.B`` call edges: exported methods
    of common modules. Uses an SQL filter (CommonModules / Module / exported) instead
    of scanning every method in the DB — the only tier that needs whole-DB visibility
    (a target may live in an unchanged common module). Shared by ``_bulk_insert``'s
    resolver and ``_reresolve_qualified_callers`` so build / increment / re-resolve
    produce byte-identical keys. Value ``None`` marks an ambiguous key (collision).
    """
    common: dict[tuple[str, str], str | None] = {}
    for row in conn.execute(
        "SELECT mod.rel_path, mod.object_name, me.name "
        "FROM methods me JOIN modules mod ON me.module_id = mod.id "
        "WHERE mod.category='CommonModules' AND mod.module_type='Module' "
        "AND me.is_export=1 AND mod.object_name IS NOT NULL"
    ):
        if isinstance(row, sqlite3.Row):
            rel_path, object_name, mname = row["rel_path"], row["object_name"], row["name"]
        else:
            rel_path, object_name, mname = row
        ck = (object_name.casefold(), mname.casefold())
        common[ck] = None if ck in common else rel_path
    return common


def _build_manager_modules(conn: sqlite3.Connection) -> dict[tuple[str, str], str | None]:
    """``(категория, casefold(объект)) -> rel_path`` модуля менеджера; ``None`` — модулей больше одного.

    Второй модуль одного объекта достижим: индекс на каталоге нескольких расширений или
    вложенная копия конфигурации (``parse_bsl_path`` находит категорию в любом компоненте пути).
    Общий построитель резолвера ``_bulk_insert`` и пересчёта ``_reresolve_qualified_callers``."""
    out: dict[tuple[str, str], str | None] = {}
    for row in conn.execute(
        "SELECT rel_path, category, object_name FROM modules "
        "WHERE module_type='ManagerModule' AND object_name IS NOT NULL AND category IS NOT NULL"
    ):
        if isinstance(row, sqlite3.Row):
            rel, cat, obj = row["rel_path"], row["category"], row["object_name"]
        else:
            rel, cat, obj = row
        k = (cat, obj.casefold())
        out[k] = None if k in out else rel
    return out


def _changed_manager_pairs(results) -> set[tuple[str, str]]:
    """``(категория, casefold(объект))`` модулей менеджеров из результатов разбора дельты."""
    return {
        (r.info.category, r.info.object_name.casefold())
        for r in results
        if r.info.module_type == "ManagerModule" and r.info.object_name and r.info.category
    }


def _collect_removed_resolution_targets(
    conn: sqlite3.Connection,
    removed_ids: list[int],
    changed_common_cf: set[str],
    changed_managers: set[tuple[str, str]],
) -> None:
    """Старые имена общих модулей и пары модулей менеджеров из БД ДО удаления.

    Нужны пересчёту ключей неизменённых вызывающих (``update ≡ build``): исчезнувший
    модуль виден только в прежней строке ``modules``. Чанки — под лимит переменных SQLite."""
    for chunk in _chunked(removed_ids):
        ph = ",".join("?" * len(chunk))
        for row in conn.execute(
            f"SELECT category, object_name, module_type FROM modules WHERE id IN ({ph}) "  # noqa: S608
            "AND object_name IS NOT NULL "
            "AND ((category='CommonModules' AND module_type='Module') OR module_type='ManagerModule')",
            chunk,
        ):
            cat, name, mtype = (row[0], row[1], row[2]) if not isinstance(row, sqlite3.Row) else tuple(row)
            if mtype == "ManagerModule":
                if cat:
                    changed_managers.add((cat, name.casefold()))
            else:
                changed_common_cf.add(name.casefold())


def _manager_callee_key(managers: dict[tuple[str, str], str | None], via: str, callee: str) -> str:
    """Ключ уровня manager. Модуль есть и он один — реальный путь; иначе синтетический с ведущим '/'.

    Зависит только от текста вызова и наличия модуля, не от набора его методов: так ``update``
    пересчитывает ключ лишь при появлении/исчезновении модуля, а платформенный метод получает
    инертный ключ (такого метода в модуле нет). Ведущий ``/`` обязателен: на EDT реальный путь
    модуля — ``Catalogs/X/ManagerModule.bsl``, и синтетический ключ без него совпал бы с реальным,
    превратив спорное ребро в точное. Синтетический ключ целью ``_resolve_target_key`` не бывает
    (тот строит ключи только из реальных ``rel_path``): точных строк он не порождает, а из
    эвристики по имени ребро уходит — ради этого он и заводится."""
    obj, _, method = callee.partition(".")
    rel = managers.get((via, obj.casefold()))
    return _make_callee_key(rel or f"/{via}/{obj}/ManagerModule.bsl", method)


def _callee_short_expr(col: str = "callee_name") -> str:
    """SQL expression yielding the bare method name (suffix after the dot).

    ``callee_name`` has ALWAYS 0 or 1 dot (extractor regex ``(\\w+)\\.(\\w+)``),
    so the substring after the dot is the method name; with no dot the column
    itself is the name. This is the SINGLE SOURCE of the expression used by both
    the ``idx_calls_callee_short`` index DDL and ``get_callers`` query-building
    (Codex finding 2 — copies would silently drift into a full-scan regression).
    """
    return f"(CASE WHEN instr({col},'.')>0 THEN substr({col}, instr({col},'.')+1) ELSE {col} END)"


def _callee_match_clause(proc_name: str, col: str = "callee_name") -> tuple[str, str]:
    """Indexed equality clause matching callers of ``proc_name``; (sql, param).

    Replaces the leading-wildcard ``callee_name = ? OR callee_name LIKE '%.name'``
    (the ``%`` prefix forbade index use → full scan of ~3.7M rows). Because
    ``callee_name`` has ≤1 dot:

    * **bare ``proc_name``** → match the method-name suffix
      (``idx_calls_callee_short``): equals ``proc_name`` for both bare and
      ``X.proc_name`` qualified edges — same recall as the old clause, indexed.
    * **dotted ``Module.Method``** → match the FULL ``callee_name``
      (``idx_calls_callee``), preserving legacy behavior (a suffix match would
      drop the qualifier; the old ``LIKE '%.Module.Method'`` never fired at ≤1 dot).

    ``COLLATE NOCASE`` is load-bearing: without it the planner ignores the
    case-insensitive expression index and falls back to a scan.
    """
    if "." in proc_name:
        return (f"{col} = ? COLLATE NOCASE", proc_name)
    return (f"{_callee_short_expr(col)} = ? COLLATE NOCASE", proc_name)


def _exact_callers_base_select(kind_col: str) -> str:
    """SELECT-часть страницы точного режима ``get_callers``: строка ребра + её метод и модуль.

    ``edge_id`` (``calls.id``) наружу не отдается — он нужен только порядку строк на одной линии."""
    return (
        "SELECT c.line AS call_line, c.callee_name, c.callee_key AS edge_callee_key, c.id AS edge_id, "
        "m.name AS caller_name, "
        "m.is_export AS caller_is_export, mod.rel_path, mod.object_name, "
        f"mod.category, mod.module_type{kind_col} "
        "FROM calls c JOIN methods m ON m.id = c.caller_id "
        "JOIN modules mod ON mod.id = m.module_id "
    )


# Хвост страницы по одному условию (неэкспортная цель): порядок и пагинация.
_CALLERS_PAGE_TAIL = " ORDER BY mod.rel_path, call_line LIMIT ? OFFSET ?"


def _exact_callers_page_sql(kind_col: str, match_sql: str, kind_ok: str) -> str:
    """Страница точного режима ``get_callers``; параметры по порядку: ключ цели, имя, LIMIT, OFFSET.

    Только для экспортной цели: неэкспортную зовут лишь по ключу, ей хватает одного SELECT. Точные
    ребра (``callee_key = ключ``) и эвристика по имени (ключа нет, совпало короткое имя) идут двумя
    ветками ``UNION ALL`` — по ``callee_key`` множества не пересекаются. Один запрос вида
    ``(callee_key = ? OR (callee_key IS NULL AND <имя> = ? COLLATE NOCASE))`` SQLite 3.54.1 выполняет
    перебором всей таблицы ``calls``: терм с явным ``COLLATE NOCASE`` внутри OR он больше не пускает в
    multi-index OR (на ERP-индексе ~1.2 с на запрос вместо единиц миллисекунд). Ветки планируются
    порознь, поэтому их индексы доступны и на 3.54.1; план каждой — обычный выбор планировщика по
    статистике (на боевых индексах обе идут по своим). Унарный «+» у ``IS NULL`` не дает ветке по имени
    брать idx_calls_callee_key (строк без ключа — около половины таблицы).

    Порядок при равных ``rel_path`` и ``line`` закреплен: точное ребро первым, затем ``calls.id``.
    Прежде он зависел от плана — у multi-index OR точное ребро шло первым, у перебора первым шел
    вызов, который в исходнике стоит раньше. От него зависит ``edge_exact`` первой строки страницы, а
    по нему ``find_path`` судит о точности шага.
    """
    base = _exact_callers_base_select(kind_col)
    # Обертка нужна ради порядка: у compound SELECT с LIMIT порядок задается только именами столбцов
    # результата, а «точное ребро первым» — выражение над ними.
    return (
        "SELECT * FROM ("
        + base
        + f"WHERE c.callee_key = ?{kind_ok}"
        + " UNION ALL "
        + base
        + f"WHERE +c.callee_key IS NULL AND {match_sql}{kind_ok}"
        + ") ORDER BY rel_path, call_line, edge_callee_key IS NULL, edge_id LIMIT ? OFFSET ?"
    )


# v1.42.0: член цепочки `<…>.Менеджер.М(` — вызов метода МЕНЕДЖЕРА объекта, известного только во
# время выполнения (диспетчеры подключаемых команд БСП: `СведенияОбОбъекте.Менеджер.ДобавитьКомандыПечати(…)`).
# Ключа у такой строки нет (адресат статически не определен), но это настоящий вызов, и отсекать его,
# как прочие члены цепочки, граф не должен: строка — кандидат по имени. В режиме по имени — без подсказки,
# в точном — только у цели в модуле менеджера (у общего модуля, формы и модуля объекта получателя
# `.Менеджер` не бывает). Голова сравнивается после casefold: в SQL — `py_casefold` ридера, в живом
# слое расширений — `_is_manager_member`; правило одно.
_MANAGER_MEMBER_HEADS_CF: frozenset[str] = frozenset({"менеджер", "manager"})


def _is_manager_member(callee_name: str) -> bool:
    """Голова ``callee_name`` члена цепочки — ``Менеджер``/``Manager`` (без учета регистра)."""
    return callee_name.partition(".")[0].casefold() in _MANAGER_MEMBER_HEADS_CF


def _is_manager_module_key(key: str) -> bool:
    """Ключ цели ``<rel_path>::метод`` указывает в модуль менеджера. Имя файла — то же правило, что у
    ``parse_bsl_path`` (``ManagerModule.bsl`` без учета регистра; ``ValueManagerModule.bsl`` — нет)."""
    return key.rpartition("::")[0].rpartition("/")[2].casefold() == "managermodule.bsl"


def _graph_kind_clause(prefix: str, manager_member: bool) -> str:
    """Фильтр вида ребра графа (v17): прямой вызов и запуск со статическим адресатом, при
    ``manager_member`` — и член цепочки ``<…>.Менеджер.М(``. Прочие члены цепочки
    (``Объект.ОМ.Метод()``) и вычисляемые запуски в граф не попадают. ``prefix`` — ``'c.'`` или ``''``.
    Скобки обязательны: без них OR пропустил бы лишние строки в каждый запрос."""
    kind, name = f"{prefix}call_kind", f"{prefix}callee_name"
    member = ""
    if manager_member:
        heads = ", ".join(f"'{h}'" for h in sorted(_MANAGER_MEMBER_HEADS_CF))
        member = f" OR ({kind} = 'member' AND py_casefold(substr({name}, 1, instr({name}, '.') - 1)) IN ({heads}))"
    return f" AND ({kind} IS NULL OR {kind} = 'background'{member})"


# module_hint normalization for IndexReader.get_callers / find_call_hierarchy.
# Maps a casefolded RU/EN singular metadata prefix → the ``modules.category``
# value. This is a module-level map living next to IndexReader on purpose: the
# analogous bsl_helpers._normalize_object_ref / _RU_META_PREFIXES are nested
# inside the make_bsl_helpers closure and are NOT importable here (would create
# a circular dependency). Keep this minimal and aligned with
# format_detector.METADATA_CATEGORIES.
_HINT_PREFIX_TO_CATEGORY: dict[str, str] = {
    "документ": "Documents",
    "document": "Documents",
    "справочник": "Catalogs",
    "catalog": "Catalogs",
    "перечисление": "Enums",
    "enum": "Enums",
    "регистрсведений": "InformationRegisters",
    "informationregister": "InformationRegisters",
    "регистрнакопления": "AccumulationRegisters",
    "accumulationregister": "AccumulationRegisters",
    "регистрбухгалтерии": "AccountingRegisters",
    "accountingregister": "AccountingRegisters",
    "регистррасчета": "CalculationRegisters",
    "calculationregister": "CalculationRegisters",
    "планвидовхарактеристик": "ChartsOfCharacteristicTypes",
    "chartofcharacteristictypes": "ChartsOfCharacteristicTypes",
    "плансчетов": "ChartsOfAccounts",
    "chartofaccounts": "ChartsOfAccounts",
    "планвидоврасчета": "ChartsOfCalculationTypes",
    "chartofcalculationtypes": "ChartsOfCalculationTypes",
    "планобмена": "ExchangePlans",
    "exchangeplan": "ExchangePlans",
    "бизнеспроцесс": "BusinessProcesses",
    "businessprocess": "BusinessProcesses",
    "задача": "Tasks",
    "task": "Tasks",
    "отчет": "Reports",
    "report": "Reports",
    "обработка": "DataProcessors",
    "dataprocessor": "DataProcessors",
    "константа": "Constants",
    "constant": "Constants",
    "общиймодуль": "CommonModules",
    "commonmodule": "CommonModules",
}


def _normalize_module_hint(hint: str) -> tuple[str | None, str | None, str | None]:
    """Normalize a ``module_hint`` into ``(rel_path, category, object_name)``.

    Three accepted forms (exactly one tuple slot is populated besides
    ``object_name`` for the public form):
      - ``rel_path`` (contains ``/`` or ``\\``) → ``(<norm_path>, None, None)`` —
        the most precise, unambiguous form (used for deep propagation);
      - public ``Документ.X`` / ``Document.X`` (RU/EN prefix) →
        ``(None, "Documents", "X")``;
      - bare ``object_name`` (``РеализацияТоваровУслуг``) →
        ``(None, None, "X")``.

    Returns all-``None`` for an empty/None hint. An unknown dotted prefix is
    treated as a bare object_name (it simply will not match → no exact mode,
    name-based fallback still applies).
    """
    if not hint:
        return (None, None, None)
    h = hint.strip()
    if not h:
        return (None, None, None)
    if "/" in h or "\\" in h:
        return (h.replace("\\", "/"), None, None)
    if "." in h:
        prefix, _, obj = h.partition(".")
        category = _HINT_PREFIX_TO_CATEGORY.get(prefix.casefold())
        if category and obj:
            return (None, category, obj)
        # Unknown prefix — not a recognized metadata reference; treat the whole
        # token as a bare object_name (will not match a dotted object_name).
        return (None, None, h)
    return (None, None, h)


# ---------------------------------------------------------------------------
# SQL schema
# ---------------------------------------------------------------------------
_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS modules (
    id INTEGER PRIMARY KEY,
    rel_path TEXT UNIQUE NOT NULL,
    category TEXT,
    object_name TEXT,
    module_type TEXT,
    form_name TEXT,
    is_form INTEGER DEFAULT 0,
    mtime REAL,
    size INTEGER,
    launch_marker INTEGER
);

CREATE TABLE IF NOT EXISTS methods (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id),
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    is_export INTEGER DEFAULT 0,
    params TEXT,
    line INTEGER,
    end_line INTEGER,
    loc INTEGER
);

CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    caller_id INTEGER NOT NULL REFERENCES methods(id),
    callee_name TEXT NOT NULL,
    line INTEGER,
    callee_key TEXT,
    -- v17: категория коллекции менеджера у вызова Коллекция.X.Метод() ('Catalogs',
    -- 'Documents', ...), иначе NULL. callee_name при этом хранит 'X.Метод' — инвариант
    -- «не больше одной точки» сохраняется.
    callee_via TEXT,
    -- v17: вид ребра. NULL — прямой вызов; 'member' — метод члена цепочки
    -- (Объект.Товары.Добавить()), получатель не модуль; 'background' — запуск по имени
    -- со статическим адресатом; 'background_dynamic' — кандидат запуска без доказанного
    -- статического ребра (callee_name пуст).
    call_kind TEXT
);

CREATE INDEX IF NOT EXISTS idx_mod_object ON modules(object_name);
CREATE INDEX IF NOT EXISTS idx_mod_category ON modules(category);
CREATE INDEX IF NOT EXISTS idx_meth_name ON methods(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_meth_module ON methods(module_id);
-- Индексы calls — в _CALLS_INDEX_SQL (полная сборка строит их после массовой вставки).
-- idx_calls_caller removed: saves ~56MB on ERP, update uses callee-based cleanup instead

-- Level-2 metadata tables (optional, controlled by --no-metadata flag)
CREATE TABLE IF NOT EXISTS event_subscriptions (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    synonym TEXT,
    event TEXT,
    handler_module TEXT,
    handler_procedure TEXT,
    source_types TEXT,
    source_count INTEGER,
    file TEXT,
    -- v16: НАБОРЫ типов-источников (платформенный cfg:DocumentObject либо
    -- cfg:DefinedType.X). Хранятся ОТДЕЛЬНО от source_types и раскрываются НА
    -- ЧТЕНИИ: один DefinedType даёт до 608 ссылок, и разворот на сборке утяжелил
    -- бы каждую строку. Следствие для чтения: source_count == 0 БОЛЬШЕ НЕ
    -- означает catch-all — catch-all это «source_types И source_type_sets пусты».
    source_type_sets TEXT
);
CREATE INDEX IF NOT EXISTS idx_es_name ON event_subscriptions(name);

CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    synonym TEXT,
    method_name TEXT,
    handler_module TEXT,
    handler_procedure TEXT,
    use INTEGER DEFAULT 1,
    predefined INTEGER DEFAULT 0,
    restart_count INTEGER DEFAULT 0,
    restart_interval INTEGER DEFAULT 0,
    file TEXT
);
CREATE INDEX IF NOT EXISTS idx_sj_name ON scheduled_jobs(name);

CREATE TABLE IF NOT EXISTS functional_options (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    synonym TEXT,
    location TEXT,
    content TEXT,
    file TEXT
);
CREATE INDEX IF NOT EXISTS idx_fo_name ON functional_options(name);

-- Level-3: role rights (normalized, one row per right)
CREATE TABLE IF NOT EXISTS role_rights (
    id INTEGER PRIMARY KEY,
    role_name TEXT NOT NULL,
    object_name TEXT NOT NULL,
    right_name TEXT NOT NULL,
    file TEXT
);
CREATE INDEX IF NOT EXISTS idx_rr_object ON role_rights(object_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_rr_role ON role_rights(role_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_rr_right ON role_rights(right_name);

-- Level-3: register movements (in-band, extracted during BSL processing)
CREATE TABLE IF NOT EXISTS register_movements (
    id INTEGER PRIMARY KEY,
    document_name TEXT NOT NULL,
    register_name TEXT NOT NULL,
    source TEXT DEFAULT 'code',
    file TEXT,
    -- v16: ограниченный по длине фрагмент кода, ДОКАЗАВШИЙ строку. Агент
    -- проверяет кандидата, не перечитывая модуль (обработчик бывает только в
    -- CFE, куда песочный read_file не пускает).
    evidence TEXT,
    -- v16: вид строки source='unresolved' — 'dynamic_name' (имя регистра
    -- вычисляется во время исполнения) либо 'unknown_register' (литерал есть,
    -- регистра с таким именем в каталоге нет). У всех прочих строк NULL:
    -- evidence — свободный текст и машинным дискриминатором быть не может.
    kind TEXT
);
CREATE INDEX IF NOT EXISTS idx_rm_document ON register_movements(document_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_rm_register ON register_movements(register_name COLLATE NOCASE);

-- v16 (Задача 7): ОБЪЯВЛЕННЫЙ состав движений документа — <RegisterRecords> в
-- CF-XML / повторяющийся <registerRecords> в EDT-.mdo. Отдельная таблица, а не
-- строки в register_movements: те молча изменили бы каждый существующий
-- счётчик (erp_mechanisms/manager_tables/adapted) и ответ find_register_writers.
CREATE TABLE IF NOT EXISTS declared_register_records (
    id INTEGER PRIMARY KEY,
    document_ref TEXT NOT NULL,
    register_ref TEXT NOT NULL,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drr_document ON declared_register_records(document_ref COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_drr_register ON declared_register_records(register_ref COLLATE NOCASE);

-- v16 (Задача 8): флаг уровня роли setForNewObjects. Строка есть у КАЖДОЙ роли
-- (в том числе с флагом 0) — иначе «роли нет в таблице» и «флаг не взведён»
-- были бы неотличимы.
CREATE TABLE IF NOT EXISTS role_flags (
    id INTEGER PRIMARY KEY,
    role_name TEXT NOT NULL,
    set_for_new_objects INTEGER NOT NULL DEFAULT 0,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rf_role ON role_flags(role_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_rf_flag ON role_flags(set_for_new_objects);

-- v16 (Задача 8): ИСКЛЮЧЕНИЯ флагованной роли — записи объекта, где право
-- выключено явно (<value>false</value>).
CREATE TABLE IF NOT EXISTS role_exclusions (
    id INTEGER PRIMARY KEY,
    role_name TEXT NOT NULL,
    object_name TEXT NOT NULL,
    right_name TEXT NOT NULL,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rx_object ON role_exclusions(object_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_rx_role ON role_exclusions(role_name COLLATE NOCASE);

-- v16 (Задача 11): свойства общих модулей. EDT ОПУСКАЕТ ложные флаги целиком,
-- поэтому отсутствие узла читается как 0, а не как «неизвестно», — иначе два
-- формата дали бы разные ответы на одну конфигурацию.
CREATE TABLE IF NOT EXISTS common_module_props (
    id INTEGER PRIMARY KEY,
    module_name TEXT NOT NULL,
    global_ INTEGER NOT NULL DEFAULT 0,
    server INTEGER NOT NULL DEFAULT 0,
    server_call INTEGER NOT NULL DEFAULT 0,
    privileged INTEGER NOT NULL DEFAULT 0,
    external_connection INTEGER NOT NULL DEFAULT 0,
    client_managed INTEGER NOT NULL DEFAULT 0,
    client_ordinary INTEGER NOT NULL DEFAULT 0,
    return_values_reuse TEXT,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cmp_name ON common_module_props(module_name COLLATE NOCASE);

-- v16 (Задача 11): константы конфигурации с типом значения. Тип хранится в
-- ФОРМЕ ССЫЛКИ (CatalogRef.X), тем же путём, что типы реквизитов, — канонизация
-- здесь дала бы пустую строку на примитивах и Catalog.X там, где соседний
-- реквизит в том же ответе показывает CatalogRef.X.
CREATE TABLE IF NOT EXISTS constants (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    synonym TEXT,
    value_type TEXT,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_const_name ON constants(name COLLATE NOCASE);

-- v16 (Задача 11): макеты. owner_ref пуст у ОБЩИХ макетов — владельца у них нет.
CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY,
    owner_ref TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    synonym TEXT,
    template_type TEXT,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tpl_owner ON templates(owner_ref COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_tpl_name ON templates(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_tpl_type ON templates(template_type);

-- Level-3: enum values
CREATE TABLE IF NOT EXISTS enum_values (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    synonym TEXT,
    values_json TEXT NOT NULL,
    source_file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_enum_name ON enum_values(name COLLATE NOCASE);

-- Level-3: subsystem content (normalized, one row per subsystem-object pair)
CREATE TABLE IF NOT EXISTS subsystem_content (
    id INTEGER PRIMARY KEY,
    subsystem_name TEXT NOT NULL,
    subsystem_synonym TEXT,
    object_ref TEXT NOT NULL,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sc_object ON subsystem_content(object_ref COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_sc_subsystem ON subsystem_content(subsystem_name COLLATE NOCASE);

-- Level-4: file navigation index (glob/tree/find_files acceleration)
CREATE TABLE IF NOT EXISTS file_paths (
    id INTEGER PRIMARY KEY,
    rel_path TEXT NOT NULL UNIQUE,
    extension TEXT NOT NULL,
    dir_path TEXT NOT NULL,
    filename TEXT NOT NULL,
    depth INTEGER NOT NULL,
    size INTEGER,
    mtime REAL
);
CREATE INDEX IF NOT EXISTS idx_fp_ext ON file_paths(extension);
CREATE INDEX IF NOT EXISTS idx_fp_dir ON file_paths(dir_path);
CREATE INDEX IF NOT EXISTS idx_fp_filename ON file_paths(filename COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_fp_depth ON file_paths(depth);

-- Level-5: integration metadata
CREATE TABLE IF NOT EXISTS http_services (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    root_url TEXT NOT NULL,
    templates_json TEXT NOT NULL,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hs_name ON http_services(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS web_services (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    namespace TEXT NOT NULL,
    operations_json TEXT NOT NULL,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ws_name ON web_services(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS xdto_packages (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    namespace TEXT NOT NULL,
    types_json TEXT NOT NULL,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_xp_name ON xdto_packages(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_xp_ns ON xdto_packages(namespace);

-- Level-6: object synonyms (business-name search)
CREATE TABLE IF NOT EXISTS object_synonyms (
    id INTEGER PRIMARY KEY,
    object_name TEXT NOT NULL,
    category TEXT NOT NULL,
    synonym TEXT NOT NULL,
    file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_synonyms_object ON object_synonyms(object_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_synonyms_synonym ON object_synonyms(synonym COLLATE NOCASE);

-- Level-7: regions and module headers (semantic context)
CREATE TABLE IF NOT EXISTS regions (
    id INTEGER PRIMARY KEY,
    module_id INTEGER REFERENCES modules(id),
    name TEXT NOT NULL,
    line INTEGER NOT NULL,
    end_line INTEGER
);
CREATE INDEX IF NOT EXISTS idx_regions_module ON regions(module_id);
CREATE INDEX IF NOT EXISTS idx_regions_name ON regions(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS module_headers (
    module_id INTEGER PRIMARY KEY REFERENCES modules(id),
    header_comment TEXT NOT NULL
);

-- Level-8: extension overrides (связь исходный объект ↔ расширенный метод)
CREATE TABLE IF NOT EXISTS extension_overrides (
    id INTEGER PRIMARY KEY,
    -- Исходный объект (ЧТО перехвачено)
    object_name TEXT NOT NULL,
    source_path TEXT NOT NULL DEFAULT '',
    source_module_id INTEGER,
    target_method TEXT NOT NULL,
    target_method_line INTEGER,
    -- Тип перехвата
    annotation TEXT NOT NULL,
    -- Расширение (КТО перехватил)
    extension_name TEXT NOT NULL,
    extension_purpose TEXT,
    extension_method TEXT,
    extension_root TEXT NOT NULL,
    ext_module_path TEXT NOT NULL,
    ext_line INTEGER,
    -- v18: перехват из XML формы расширения (callType) — элемент ('' — сама форма; у команды —
    -- имя команды) и событие платформы (у команды — 'Action'); у строк из аннотаций оба NULL
    form_item TEXT,
    form_event TEXT
);
CREATE INDEX IF NOT EXISTS idx_eo_object ON extension_overrides(object_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_eo_method ON extension_overrides(target_method COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_eo_source ON extension_overrides(source_module_id);
CREATE INDEX IF NOT EXISTS idx_eo_ext ON extension_overrides(extension_name COLLATE NOCASE);

-- Level-11: object attributes (реквизиты, измерения, ресурсы с типами)
CREATE TABLE IF NOT EXISTS object_attributes (
    id INTEGER PRIMARY KEY,
    object_name TEXT NOT NULL,
    category TEXT NOT NULL,
    attr_name TEXT NOT NULL,
    attr_synonym TEXT,
    attr_type TEXT,
    attr_kind TEXT NOT NULL,
    ts_name TEXT,
    source_file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oa_object ON object_attributes(object_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_oa_attr ON object_attributes(attr_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_oa_category ON object_attributes(category);

-- Level-11: predefined items (предопределённые элементы ПВХ, справочников, планов счетов)
CREATE TABLE IF NOT EXISTS predefined_items (
    id INTEGER PRIMARY KEY,
    object_name TEXT NOT NULL,
    category TEXT NOT NULL,
    item_name TEXT NOT NULL,
    item_synonym TEXT,
    item_code TEXT,
    types_json TEXT,
    is_folder INTEGER DEFAULT 0,
    source_file TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pi_object ON predefined_items(object_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_pi_item ON predefined_items(item_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_pi_synonym ON predefined_items(item_synonym COLLATE NOCASE);

-- Level-12 (v1.9.0): metadata references reverse-index for find_references_to_object
CREATE TABLE IF NOT EXISTS metadata_references (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_object   TEXT NOT NULL,
    source_category TEXT NOT NULL,
    ref_object      TEXT NOT NULL,
    ref_kind        TEXT NOT NULL,
    used_in         TEXT NOT NULL,
    path            TEXT NOT NULL,
    line            INTEGER
);
CREATE INDEX IF NOT EXISTS idx_mref_ref      ON metadata_references(ref_object);
CREATE INDEX IF NOT EXISTS idx_mref_src      ON metadata_references(source_object);
CREATE INDEX IF NOT EXISTS idx_mref_kind     ON metadata_references(ref_kind);
CREATE INDEX IF NOT EXISTS idx_mref_category ON metadata_references(source_category);

-- Level-12: exchange plan content (specialised — for find_exchange_plan_content fast path)
CREATE TABLE IF NOT EXISTS exchange_plan_content (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_name   TEXT NOT NULL,
    object_ref  TEXT NOT NULL,
    auto_record INTEGER NOT NULL,
    path        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_epc_plan ON exchange_plan_content(plan_name);
CREATE INDEX IF NOT EXISTS idx_epc_ref  ON exchange_plan_content(object_ref);

-- Level-12: defined types (for find_defined_types)
CREATE TABLE IF NOT EXISTS defined_types (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    type_refs_json TEXT NOT NULL,
    path           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dt_name ON defined_types(name);

-- Level-12: characteristic types (ChartsOfCharacteristicTypes Type list)
CREATE TABLE IF NOT EXISTS characteristic_types (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    pvh_name       TEXT NOT NULL,
    type_refs_json TEXT NOT NULL,
    path           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ct_pvh ON characteristic_types(pvh_name);

-- Level-13 (v1.14.0): reverse code-usage index for find_code_usages.
-- Code-derived (mirrors regions/module_headers): scanned from .bsl bodies,
-- keyed by module_id. object_ref_key = object_ref.lower() gives an indexed,
-- Unicode/Cyrillic case-insensitive exact lookup WITHOUT the py_lower UDF
-- (which is registered only on the reader connection and defeats a plain index).
CREATE TABLE IF NOT EXISTS metadata_code_usages (
    id             INTEGER PRIMARY KEY,
    module_id      INTEGER NOT NULL REFERENCES modules(id),
    object_ref     TEXT NOT NULL,
    object_ref_key TEXT NOT NULL,
    member_path    TEXT,
    usage_kind     TEXT NOT NULL,
    line           INTEGER
);
CREATE INDEX IF NOT EXISTS idx_mcu_ref ON metadata_code_usages(object_ref_key);
"""

# Вторичные индексы calls. Полная сборка создает их ПОСЛЕ массовой вставки (`_bulk_insert`):
# поддерживать четыре B-дерева на каждой из миллионов вставок дороже, чем построить их один раз
# сортировкой. Прочие пути (`update`, пустой репозиторий) получают их вместе со схемой —
# `_SCHEMA_SQL` по-прежнему полная. Текст операторов не менять: `sqlite_master` хранит его.
_CALLS_INDEX_SQL = """\
CREATE INDEX IF NOT EXISTS idx_calls_callee ON calls(callee_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_calls_callee_key ON calls(callee_key);
-- v17: частичный индекс по запускам (~1-2 тыс. строк). Запрос обязан содержать ТОЧНО терм
-- call_kind IN ('background', 'background_dynamic'), иначе планировщик индекс не возьмёт.
CREATE INDEX IF NOT EXISTS idx_calls_by_name ON calls(call_kind)
    WHERE call_kind IN ('background', 'background_dynamic');
"""
# Expression index for the bare method-name suffix (v1.16.0): lets get_callers /
# find_call_hierarchy match callers by method name via index equality instead of
# a leading-wildcard ``LIKE '%.name'`` full scan. Appended (not f-string-ified
# into the big literal above) so the DDL is built from the SINGLE-SOURCE
# _callee_short_expr — covers BOTH executescript sites (empty-repo + normal build)
# with no DDL duplication / drift (Codex round-4).
_CALLS_INDEX_SQL += (
    f"CREATE INDEX IF NOT EXISTS idx_calls_callee_short ON calls({_callee_short_expr('callee_name')} COLLATE NOCASE);\n"
)
_SCHEMA_NO_CALLS_INDEX_SQL = _SCHEMA_SQL
_SCHEMA_SQL = _SCHEMA_NO_CALLS_INDEX_SQL + _CALLS_INDEX_SQL
# Кеш страниц SQLite полной сборки, КиБ (PRAGMA cache_size=-N).
_BUILD_CACHE_KIB = 256 * 1024
# Финальный VACUUM сборки — только при такой доле свободных страниц файла.
_VACUUM_MIN_FREE_RATIO = 0.10


# ---------------------------------------------------------------------------
# Category → Russian display name mapping for object synonyms
# ---------------------------------------------------------------------------
_CATEGORY_RU: dict[str, str] = {
    "CommonModules": "Общий модуль",
    "Documents": "Документ",
    "Catalogs": "Справочник",
    "InformationRegisters": "Регистр сведений",
    "AccumulationRegisters": "Регистр накопления",
    "AccountingRegisters": "Регистр бухгалтерии",
    "CalculationRegisters": "Регистр расчёта",
    "Reports": "Отчёт",
    "DataProcessors": "Обработка",
    "Constants": "Константа",
    "Enums": "Перечисление",
    "ChartsOfAccounts": "План счетов",
    "ChartsOfCharacteristicTypes": "План видов характеристик",
    "ChartsOfCalculationTypes": "План видов расчёта",
    "CommonForms": "Общая форма",
    "CommonCommands": "Общая команда",
    "CommonTemplates": "Общий макет",
    "BusinessProcesses": "Бизнес-процесс",
    "Tasks": "Задача",
    "ExchangePlans": "План обмена",
    "Roles": "Роль",
    "DocumentJournals": "Журнал документов",
    "FilterCriteria": "Критерий отбора",
    "SettingsStorages": "Хранилище настроек",
    "Subsystems": "Подсистема",
    "XDTOPackages": "XDTO-пакет",
    "ExternalDataSources": "Внешний источник данных",
    "HTTPServices": "HTTP-сервис",
    "WebServices": "Веб-сервис",
    "EventSubscriptions": "Подписка на событие",
    "ScheduledJobs": "Регламентное задание",
    "FunctionalOptions": "Функциональная опция",
    "DefinedTypes": "Определяемый тип",
}


def strip_category_prefix(category: str | None, stored: str) -> str:
    """Синоним объекта без префикса вида (v1.46.0, Д9): ``object_synonyms.synonym`` хранит
    ``«<Категория>: <синоним>»`` (ради поиска по виду), а наружу синоним идёт как в описателе. Снимается
    ровно ``f"{_CATEGORY_RU.get(category, category)}: "`` в начале — не «до первого двоеточия»: ``': '`` бывает
    и внутри самого синонима. Нет такого префикса — строка как есть."""
    if not stored:
        return stored
    prefix = f"{_CATEGORY_RU.get(category or '', category or '')}: "
    return stored[len(prefix) :] if stored.startswith(prefix) else stored


# Map: top-level category folder -> 1C metadata type singular prefix (used in `used_in`)
_CATEGORY_TO_TYPE_PREFIX: dict[str, str] = {
    "Documents": "Document",
    "Catalogs": "Catalog",
    "Enums": "Enum",
    "InformationRegisters": "InformationRegister",
    "AccumulationRegisters": "AccumulationRegister",
    "AccountingRegisters": "AccountingRegister",
    "CalculationRegisters": "CalculationRegister",
    "ChartsOfAccounts": "ChartOfAccounts",
    "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypes",
    "ChartsOfCalculationTypes": "ChartOfCalculationTypes",
    "ExchangePlans": "ExchangePlan",
    "BusinessProcesses": "BusinessProcess",
    "Tasks": "Task",
    "Subsystems": "Subsystem",
    "FunctionalOptions": "FunctionalOption",
    "EventSubscriptions": "EventSubscription",
    "Roles": "Role",
    "Constants": "Constant",
    "Reports": "Report",
    "DataProcessors": "DataProcessor",
    "DefinedTypes": "DefinedType",
    "CommonCommands": "CommonCommand",
    "DocumentJournals": "DocumentJournal",
    "FilterCriteria": "FilterCriterion",
    # v1.47.0: владелец форм — строки ссылок из форм (`_FORM_SOURCE_REF_KINDS`) называют его типом, как прочих
    # владельцев (прежде голова `used_in` была именем папки `SettingsStorages`).
    "SettingsStorages": "SettingsStorage",
    # v1.50.0 (Д9, Д15): источник `common_attribute_content` и ссылок разделения (`CommonAttribute.<Имя>.…`).
    "CommonAttributes": "CommonAttribute",
}

# Top-level categories that contribute rows into metadata_references.
# Used for category-aware DELETE during incremental git fast path.
_METADATA_REFERENCES_TRIGGER_CATEGORIES: frozenset[str] = frozenset(
    {
        "Documents",
        "Catalogs",
        "InformationRegisters",
        "AccumulationRegisters",
        "AccountingRegisters",
        "CalculationRegisters",
        "ChartsOfCharacteristicTypes",
        "ChartsOfAccounts",
        "ChartsOfCalculationTypes",
        "Enums",
        "ExchangePlans",
        "DefinedTypes",
        "CommonCommands",
        "Subsystems",
        "FunctionalOptions",
        "EventSubscriptions",
        "Roles",
        "Tasks",
        "BusinessProcesses",
        "Constants",
        "DocumentJournals",
        "FilterCriteria",
        "Reports",
        "DataProcessors",
        # v1.50.0 (Д9, Д15): общие реквизиты — состав и ссылки разделения.
        "CommonAttributes",
    }
)

_SYNONYM_CATEGORIES: frozenset[str] = frozenset(_CATEGORY_RU.keys())

# Categories with object attributes (реквизиты, измерения, ресурсы, ТЧ).
# v1.47.0: и восемь категорий вне прежних шести — их описатели дают в индекс строки `object_attributes` и все
# ссылки, которые разбирает `parse_metadata_xml`, тем же циклом (прежде у бизнес-процессов, задач, планов счетов,
# видов расчёта и обмена отдельный цикл v16 эмитил только `based_on`, а у обработок, отчётов и регистров расчёта —
# ничего). Каждая категория списка обязана быть в `_METADATA_REFERENCES_TRIGGER_CATEGORIES` (тест), иначе
# bulk-fallback не сотрёт её ссылок. Список не управляет whitelist'ом точечного обновления (`_POINTWISE_ELIGIBLE_*`).
_ATTR_CATEGORIES: list[str] = [
    "Documents",
    "Catalogs",
    "InformationRegisters",
    "AccumulationRegisters",
    "AccountingRegisters",
    "ChartsOfCharacteristicTypes",
    "BusinessProcesses",
    "Tasks",
    "ChartsOfAccounts",
    "ChartsOfCalculationTypes",
    "ExchangePlans",
    "DataProcessors",
    "Reports",
    "CalculationRegisters",
]

# v1.47.0: категории, чей описатель даёт только ссылки (реквизитов нет): журнал документов — регистрируемые
# документы, критерий отбора — тип и состав. Каждая обязана быть в `_METADATA_REFERENCES_TRIGGER_CATEGORIES` (тест).
# v1.50.0 (Д9, Д15): и общие реквизиты — состав (`common_attribute_content`) и ссылки разделения (`linked_object`).
_REFS_ONLY_CATEGORIES: list[str] = ["DocumentJournals", "FilterCriteria", "CommonAttributes"]

# v16 (Задача 9): категории, которые ПОДДЕРЖИВАЮТ ввод на основании, но в
# прежние шесть категорий `_ATTR_CATEGORIES` не входили. v1.47.0: все они — в общем
# цикле `_ATTR_CATEGORIES` (отдельный цикл «только `based_on`» удалён, иначе строки
# задвоились бы); список остаётся частью `BASED_ON_EMITTING_CATEGORIES`.
#
# `Reports` и `DataProcessors` сюда НЕ входят — ввода на основании у них нет.
_BASED_ON_EXTRA_CATEGORIES: list[str] = [
    "BusinessProcesses",
    "Tasks",
    "ChartsOfAccounts",
    "ChartsOfCalculationTypes",
    "ExchangePlans",
]

# Полный набор категорий, для которых строки `based_on` В ИНДЕКСЕ ЕСТЬ. Читается
# read-time слоем: кандидат ВНЕ этого набора обязан получать `declared=None`
# («сверка невозможна»), а не `False` — иначе это уверенная ложь.
BASED_ON_EMITTING_CATEGORIES: frozenset[str] = frozenset(
    [
        "Documents",
        "Catalogs",
        "InformationRegisters",
        "AccumulationRegisters",
        "AccountingRegisters",
        "ChartsOfCharacteristicTypes",
        *_BASED_ON_EXTRA_CATEGORIES,
    ]
)

# Categories with predefined items
_PREDEFINED_CATEGORIES: list[str] = [
    "ChartsOfCharacteristicTypes",
    "Catalogs",
    "ChartsOfAccounts",
]

# ---------------------------------------------------------------------------
# Module-level helpers shared between bulk collector and pointwise refresh
# ---------------------------------------------------------------------------

# CF XML filename hints by host category (used by _find_metadata_xml fallback)
_CF_XML_HINTS: dict[str, str] = {
    "Documents": "Document",
    "Catalogs": "Catalog",
    "InformationRegisters": "RecordSet",
    "AccumulationRegisters": "RecordSet",
    "AccountingRegisters": "RecordSet",
    "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypes",
}


def _find_metadata_xml(obj_dir: Path, category: str) -> Path | None:
    """Find metadata XML for an object directory using all known layouts.

    Priority order:
        1. EDT  ``<obj_dir>/<name>.mdo``
        2. CF sibling  ``<obj_dir>.parent/<name>.xml``  (works even if obj_dir
           does not physically exist — Path.parent does not require existence)
        3. CF Ext hint  ``<obj_dir>/Ext/<Hint>.xml``
        4. CF Ext fallback — first ``*.xml`` in ``<obj_dir>/Ext``
    """
    obj_name = obj_dir.name
    mdo = obj_dir / f"{obj_name}.mdo"
    if mdo.is_file():
        return mdo
    sibling_xml = obj_dir.parent / f"{obj_name}.xml"
    if sibling_xml.is_file():
        return sibling_xml
    hint = _CF_XML_HINTS.get(category)
    if hint:
        cf = obj_dir / "Ext" / f"{hint}.xml"
        if cf.is_file():
            return cf
    ext_dir = obj_dir / "Ext"
    if ext_dir.is_dir():
        for fp in sorted(ext_dir.iterdir()):
            if fp.suffix.lower() == ".xml" and fp.is_file():
                return fp
    return None


def _iter_category_descriptors(base: Path, category: str) -> list[tuple[str, Path]]:
    """``(имя объекта, описатель)`` всех объектов категории в порядке имени — общий перечислитель циклов сборки.

    v1.47.0: объект выгрузки Конфигуратора без модулей, форм, макетов и предопределённых — один файл
    ``Категория/Имя.xml`` без каталога; прежние циклы шли по КАТАЛОГАМ объектов (``iterdir`` + ``is_dir``) и
    такой объект пропускали, а точечный ``_refresh_object`` (``_find_metadata_xml``) его строки вставлял —
    ``update ≢ build``. Объект с каталогом — ``_find_metadata_xml`` (как прежде), без каталога — ``Категория/Имя.xml``.
    Подсистемы не обслуживает (у них свой рекурсивный обход)."""
    cat_dir = base / category
    if not cat_dir.is_dir():
        return []
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    # Каталог объекта и его описатель рядом соседствуют в сортировке (`X` < `X.xml` < `XA`): имена идут в том же
    # порядке, что у прежних циклов по каталогам.
    for entry in sorted(cat_dir.iterdir()):
        if entry.is_dir():
            name, descriptor = entry.name, _find_metadata_xml(entry, category)
        elif entry.suffix.lower() == ".xml" and entry.is_file() and not (cat_dir / entry.stem).is_dir():
            name, descriptor = entry.stem, entry
        else:
            continue
        if descriptor is None or name in seen:
            continue
        seen.add(name)
        out.append((name, descriptor))
    return out


# Categories that host per-object Commands (Catalogs/X/Commands/...)
# v1.47.0: и журналы документов, и критерии отбора — у них тоже есть команды. Обе категории не входят в Group A
# (их строки обновляет bulk-fallback по категории), а цикл команд сборки гейтится `_ref_allowed(category)`, поэтому
# каждая категория списка обязана быть в `_METADATA_REFERENCES_TRIGGER_CATEGORIES` (тест).
_CMD_HOST_CATS: tuple[str, ...] = (
    "Catalogs",
    "Documents",
    "InformationRegisters",
    "AccumulationRegisters",
    "AccountingRegisters",
    "ChartsOfCharacteristicTypes",
    "ChartsOfAccounts",
    "ChartsOfCalculationTypes",
    "BusinessProcesses",
    "Tasks",
    "ExchangePlans",
    "Reports",
    "DataProcessors",
    "DocumentJournals",
    "FilterCriteria",
)

# ---------------------------------------------------------------------------
# Pointwise incremental refresh — eligibility whitelist
# ---------------------------------------------------------------------------
# Categorical tables (object_attributes / predefined_items / object_synonyms /
# metadata_references). All listed categories must be fully covered by per-object
# refresh helpers, otherwise stale rows remain in tables not handled by the
# pointwise path.
_POINTWISE_ELIGIBLE_GROUP_A: frozenset[str] = frozenset(
    {
        "Catalogs",
        "Documents",
        "InformationRegisters",
        "AccumulationRegisters",
        "AccountingRegisters",
        "ChartsOfAccounts",
    }
)
# NB: ChartsOfCharacteristicTypes intentionally NOT in whitelist — it populates
# the dedicated `characteristic_types` table via parse_pvh_characteristics; that
# requires extra per-object support and is left for a future commit.

# Global tables (one row per object, no `category` column).
_POINTWISE_ELIGIBLE_GROUP_B: frozenset[str] = frozenset(
    {
        "EventSubscriptions",
        "ScheduledJobs",
        "XDTOPackages",
    }
)

# Soft thresholds for falling back to category-wide rescan when too many objects
# changed at once (tuning candidates — adjust based on real-project telemetry).
_POINTWISE_MAX_OBJECTS = 50
_POINTWISE_MAX_RATIO = 0.5

# Map: Group B category -> SQL table that stores its rows.
_GLOBAL_TABLE_BY_CATEGORY: dict[str, str] = {
    "EventSubscriptions": "event_subscriptions",
    "ScheduledJobs": "scheduled_jobs",
    "XDTOPackages": "xdto_packages",
}

# ---------------------------------------------------------------------------
# Git utilities for incremental delta detection
# ---------------------------------------------------------------------------

_git_exe: str | None | bool = None  # cached: str=path, False=not found, None=not yet searched


class _GitDirtyResult(NamedTuple):
    """Result of a git dirty / changed-files detection.

    *paths* — detected paths (relative to base_path). May be **incomplete**
    when *unreliable_reason* is set.
    *unreliable_reason* — ``None`` when the detection is trustworthy; otherwise a
    short human-readable reason (e.g. ``"unstaged diff timeout"``) meaning a
    best-effort command timed out / failed, so *paths* may be missing real
    changes. Callers must then force a full scan instead of trusting the set.
    """

    paths: set[str]
    unreliable_reason: str | None = None
    # v1.48.0: у ``_git_changed_files`` — та же часть дельты, что дал бы ``_git_current_dirty`` (staged, unstaged,
    # untracked тех же команд): конечный dirty-снимок операции берётся отсюда, а не вторым запуском git.
    dirty: set[str] | None = None


def _git_dirty_timeout() -> int:
    """Timeout (seconds) for best-effort work-tree git commands.

    Configurable via ``RLM_GIT_DIRTY_TIMEOUT``. Defaults to 120s: on slow
    filesystems (Docker Desktop / Virtiofs on Windows) dirty detection over a
    large CRLF-vs-LF tree was measured at ~97s, so a lower bound would push the
    update into a full scan; 120s lets detection finish and keep the git fast
    path. Harmless for healthy repos (detection finishes in seconds, well under
    the ceiling). Invalid values fall back to 120.
    """
    try:
        return max(1, int(os.environ.get("RLM_GIT_DIRTY_TIMEOUT", "120")))
    except (ValueError, TypeError):
        return 120


def _lines_to_set(stdout: str) -> set[str]:
    """Parse ``--name-only`` style git output (one path per line)."""
    return {line.strip() for line in stdout.splitlines() if line.strip()}


def _parse_numstat_paths(stdout: str) -> set[str]:
    """Parse ``git diff --numstat`` output, returning the changed paths.

    Format per line: ``<added>\\t<deleted>\\t<path>`` (binary files use ``-``).
    Crucially, ``--numstat`` combined with ``--ignore-cr-at-eol`` **omits**
    files whose only difference is CRLF-vs-LF, whereas ``--name-only`` still
    lists them — so work-tree diffs use numstat to avoid re-parsing the whole
    tree when an LF index meets a CRLF checkout.
    """
    paths: set[str] = set()
    for raw in stdout.splitlines():
        if not raw.strip():
            continue
        parts = raw.split("\t", 2)
        if len(parts) == 3:
            p = parts[2].strip()
            if p:
                paths.add(p)
    return paths


def _abs_git_exe(path: str) -> str:
    """Windows: абсолютный путь к git.exe; на POSIX — без изменений.

    ``run_git`` на Windows создаёт процесс напрямую через ``CreateProcessW`` и
    передаёт ``lpApplicationName``, а тот PATH не ищет. ``shutil.which`` уже
    возвращает абсолютный путь в подавляющем большинстве случаев, но
    нормализация обязана произойти **до** записи в кеш, иначе относительный
    результат осел бы в ``_git_exe`` на весь процесс.
    """
    if os.name != "nt":
        return path
    return os.path.abspath(path)


def _find_git() -> str | None:
    """Resolve git executable path (cached).

    On Windows services ``git`` is often missing from PATH.
    Falls back to common install locations and registry.
    """
    global _git_exe  # noqa: PLW0603
    if _git_exe is not None:
        return _git_exe if _git_exe is not False else None

    found = shutil.which("git")
    if found:
        _git_exe = _abs_git_exe(found)
        logger.debug("_find_git: shutil.which → %s", _git_exe)
        return _git_exe

    # Windows fallback: check common locations
    if os.name == "nt":
        candidates = [
            os.path.expandvars(r"%ProgramFiles%\Git\cmd\git.exe"),
            os.path.expandvars(r"%ProgramFiles(x86)%\Git\cmd\git.exe"),
            os.path.expandvars(r"%LocalAppData%\Programs\Git\cmd\git.exe"),
        ]
        for c in candidates:
            if os.path.isfile(c):
                _git_exe = _abs_git_exe(c)
                logger.info("_find_git: found at %s (PATH fallback)", _git_exe)
                return _git_exe
        # Registry fallback
        try:
            import winreg

            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\GitForWindows") as key:
                        install_path = winreg.QueryValueEx(key, "InstallPath")[0]
                        candidate = os.path.join(install_path, "cmd", "git.exe")
                        if os.path.isfile(candidate):
                            _git_exe = _abs_git_exe(candidate)
                            logger.info("_find_git: found at %s (registry)", _git_exe)
                            return _git_exe
                except OSError:
                    pass
        except ImportError:
            pass

    logger.warning("_find_git: git not found (which=None, candidates checked, registry checked)")
    _git_exe = False  # cache negative result — don't retry
    return None


def _git_base_cmd(base_path: str) -> list[str] | None:
    """Return ``[git, -C, base_path, -c, safe.directory=*]`` or ``None``.

    ``safe.directory=*`` is required because Windows services run under SYSTEM
    which doesn't own user-created repos (CVE-2022-24765 protection).
    The flag is scoped to this subprocess only, not global git config.
    We never modify the repo — only read HEAD, diff, and ls-files.
    """
    git = _find_git()
    if git is None:
        return None
    return [git, "-C", base_path, "-c", "safe.directory=*"]


def _git_available(base_path: str) -> bool:
    """Check if *base_path* is inside a git work-tree **and** ``git`` is reachable."""
    cmd = _git_base_cmd(base_path)
    if cmd is None:
        logger.debug("_git_available: _find_git returned None")
        return False
    try:
        r = run_git([*cmd, "rev-parse", "--is-inside-work-tree"], timeout=10)
        ok = r.returncode == 0 and r.stdout.strip() == "true"
        if not ok:
            logger.info("_git_available: rc=%d", r.returncode)
        return ok
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        logger.info("_git_available: exception %s", type(exc).__name__)
        return False


def _git_repo_info(base_path: str) -> tuple[str, str] | None:
    """Return ``(git_root, prefix)`` or ``None`` on error.

    *prefix* is the POSIX relative path from *git_root* to *base_path*
    (empty string when they coincide).
    """
    cmd = _git_base_cmd(base_path)
    if cmd is None:
        return None
    try:
        r = run_git([*cmd, "rev-parse", "--show-toplevel"], timeout=10)
        if r.returncode != 0:
            return None
        git_root = r.stdout.strip()
        prefix = Path(base_path).resolve().relative_to(Path(git_root).resolve()).as_posix()
        if prefix == ".":
            prefix = ""
        return (git_root, prefix)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def _git_head_sha(base_path: str) -> str | None:
    """Return current HEAD SHA (40-char hex) or ``None``."""
    cmd = _git_base_cmd(base_path)
    if cmd is None:
        return None
    try:
        r = run_git([*cmd, "rev-parse", "HEAD"], timeout=10)
        return r.stdout.strip() if r.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError):
        return None


def _git_commit_exists(base_path: str, sha: str) -> bool | None:
    """Check that *sha* resolves to a commit object of the repository.

    Existence is all the git fast path needs from the stored commit: the
    committed diff (``git diff <sha> HEAD``) compares two trees and does not
    require *sha* to be an ancestor of HEAD. A commit rewritten by rebase /
    amend / force-push stays in the object store while the reflog keeps it
    (``gc.reflogExpireUnreachable``, 30 days by default).

    Returns ``True`` — the commit exists; ``False`` — git confirmed there is no
    such commit (``rev-parse -q --verify`` exit code 1: the object was pruned,
    the index was copied from another clone, a shallow history does not contain
    it); ``None`` — the check itself failed (git not found, timeout, ``OSError``,
    any other exit code, e.g. a corrupt object). The decision is made on the exit
    code only, so it does not depend on the language of git messages.
    """
    cmd = _git_base_cmd(base_path)
    if cmd is None:
        return None
    try:
        r = run_git([*cmd, "rev-parse", "-q", "--verify", f"{sha}^{{commit}}"], timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if r.returncode == 0:
        return True
    if r.returncode == 1:
        return False
    return None


def _git_changed_files(base_path: str, since_commit: str, prefix: str) -> _GitDirtyResult | None:
    """Collect all files changed since *since_commit* (committed+staged+unstaged+untracked).

    *since_commit* must exist as a commit object (see :func:`_git_commit_exists`)
    but does **not** have to be an ancestor of HEAD: the committed diff below is a
    tree-to-tree comparison, valid for any two commits. A commit rewritten by
    rebase / amend or left on another (unmerged) branch still yields exactly the
    files whose content differs from HEAD.

    Returns a :class:`_GitDirtyResult` with paths relative to *base_path*
    (prefix stripped). Returns ``None`` on a **critical** git error (caller must
    fall back to full scan). When a best-effort work-tree command times out /
    fails, the result's ``unreliable_reason`` is set: the path set may be
    incomplete and the caller must force a full scan (and persist the
    ``git_dirty_unreliable`` flag) rather than silently dropping the changes.
    """
    cmd = _git_base_cmd(base_path)
    if cmd is None:
        return None

    base_args = [*cmd, "-c", "core.quotePath=false"]
    best_effort_timeout = _git_dirty_timeout()
    unreliable_reason: str | None = None

    def _run_critical(args: list[str]) -> set[str] | None:
        """Run a critical git command; ``None`` on failure aborts the fast path."""
        try:
            r = run_git(args, timeout=60)
            if r.returncode != 0:
                return None
            return _lines_to_set(r.stdout)
        except (subprocess.TimeoutExpired, OSError):
            return None

    def _run_best_effort(args: list[str], label: str, parser=_lines_to_set) -> set[str]:
        """Run a best-effort work-tree git command.

        On timeout/error the failing command's files are skipped, but
        *unreliable_reason* is set so the caller forces a full scan instead of
        silently losing uncommitted changes.
        """
        nonlocal unreliable_reason
        try:
            r = run_git(args, timeout=best_effort_timeout)
            if r.returncode != 0:
                logger.info("_git_changed_files: %s rc=%d, marking unreliable", label, r.returncode)
                if unreliable_reason is None:
                    unreliable_reason = f"{label} rc={r.returncode}"
                return set()
            return parser(r.stdout)
        except subprocess.TimeoutExpired:
            logger.info("_git_changed_files: %s timeout, marking unreliable", label)
            if unreliable_reason is None:
                unreliable_reason = f"{label} timeout"
            return set()
        except OSError as exc:
            logger.info("_git_changed_files: %s %s, marking unreliable", label, type(exc).__name__)
            if unreliable_reason is None:
                unreliable_reason = f"{label} error"
            return set()

    def _strip_prefix(paths: set[str]) -> set[str]:
        """Strip git-root prefix to get paths relative to base_path."""
        if not prefix:
            return paths
        result: set[str] = set()
        pfx = prefix + "/"
        for p in paths:
            if p.startswith(pfx):
                result.add(p[len(pfx) :])
        return result

    # 1: committed diff — CRITICAL (compares git objects, no FS access, always fast).
    committed = _run_critical(
        [
            *base_args,
            "diff",
            "--name-only",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            since_commit,
            "HEAD",
            "--",
            ".",
        ],
    )
    if committed is None:
        return None

    # 2-3: staged & unstaged diff — BEST-EFFORT.
    # These commands stat() every file in the work-tree which can exceed the
    # subprocess timeout on Docker Desktop / Virtiofs with large projects.
    # We use --numstat (not --name-only) together with --ignore-cr-at-eol: only
    # this combination OMITS files whose sole difference is CRLF-vs-LF (index LF,
    # Windows checkout CRLF). --name-only still lists such files even with the
    # flag, which would re-parse the whole tree. (git still reads the files, so
    # the command may still time out → unreliable → full scan.)
    staged = _run_best_effort(
        [
            *base_args,
            "diff",
            "--numstat",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-cr-at-eol",
            "--cached",
            "--",
            ".",
        ],
        "staged diff",
        parser=_parse_numstat_paths,
    )
    unstaged = _run_best_effort(
        [
            *base_args,
            "diff",
            "--numstat",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-cr-at-eol",
            "--",
            ".",
        ],
        "unstaged diff",
        parser=_parse_numstat_paths,
    )

    git_root_paths = committed | staged | unstaged

    # 4: untracked files — BEST-EFFORT (same Virtiofs concern).
    # ls-files returns paths relative to -C directory (base_path) → no prefix stripping.
    ls_paths = _run_best_effort(
        [*base_args, "ls-files", "--others", "--exclude-standard"],
        "untracked",
    )

    return _GitDirtyResult(
        _strip_prefix(git_root_paths) | ls_paths,
        unreliable_reason,
        _strip_prefix(staged | unstaged) | ls_paths,
    )


def _path_inside(path: str | Path, root: str | Path) -> bool:
    """``path`` внутри каталога ``root`` (сравнение нормализованных абсолютных путей)."""
    try:
        Path(os.path.abspath(path)).relative_to(os.path.abspath(root))
    except ValueError:
        return False
    return True


def _planner_stats_present(conn: sqlite3.Connection) -> bool:
    """Статистика планировщика (``sqlite_stat1``) уже собрана и не пуста."""
    try:
        return conn.execute("SELECT 1 FROM sqlite_stat1 LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _git_current_dirty(base_path: str, prefix: str) -> _GitDirtyResult:
    """Return files currently dirty (staged+unstaged+untracked), prefix-stripped.

    Returns a :class:`_GitDirtyResult`. When a command times out / fails the
    result's ``unreliable_reason`` is set so callers can avoid overwriting a
    previously-good dirty snapshot with a partial one and can raise the
    ``git_dirty_unreliable`` flag.
    """
    cmd = _git_base_cmd(base_path)
    if cmd is None:
        return _GitDirtyResult(set(), None)
    base_args = [*cmd, "-c", "core.quotePath=false"]
    best_effort_timeout = _git_dirty_timeout()
    unreliable_reason: str | None = None

    def _run(cmd: list[str], label: str, parser=_lines_to_set) -> set[str]:
        nonlocal unreliable_reason
        try:
            r = run_git(cmd, timeout=best_effort_timeout)
            if r.returncode == 0:
                return parser(r.stdout)
            if unreliable_reason is None:
                unreliable_reason = f"{label} rc={r.returncode}"
        except subprocess.TimeoutExpired:
            if unreliable_reason is None:
                unreliable_reason = f"{label} timeout"
        except OSError:
            if unreliable_reason is None:
                unreliable_reason = f"{label} error"
        return set()

    # diff returns paths relative to git root → need prefix stripping.
    # "-- ." limits scope to base_path subtree (see _git_changed_files comment).
    # --numstat + --ignore-cr-at-eol: don't treat CRLF-vs-LF-only diffs as dirty
    # (see _parse_numstat_paths — --name-only would still list such files).
    diff_paths = _run(
        [
            *base_args,
            "diff",
            "--numstat",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-cr-at-eol",
            "--cached",
            "--",
            ".",
        ],
        "staged dirty",
        parser=_parse_numstat_paths,
    )
    diff_paths |= _run(
        [
            *base_args,
            "diff",
            "--numstat",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-cr-at-eol",
            "--",
            ".",
        ],
        "unstaged dirty",
        parser=_parse_numstat_paths,
    )
    # ls-files returns paths relative to -C directory → already correct
    ls_paths = _run([*base_args, "ls-files", "--others", "--exclude-standard"], "untracked dirty")

    stripped: set[str] = set()
    if prefix:
        pfx = prefix + "/"
        for p in diff_paths:
            if p.startswith(pfx):
                stripped.add(p[len(pfx) :])
    else:
        stripped = diff_paths

    return _GitDirtyResult(stripped | ls_paths, unreliable_reason)


# ---------------------------------------------------------------------------
# git grep — full-text search backend (opt-in: only when sources are under git)
# ---------------------------------------------------------------------------
def _git_grep_timeout() -> int:
    """Timeout (seconds) for a single ``git grep`` search.

    Configurable via ``RLM_GIT_SEARCH_TIMEOUT``. Defaults to 30s: ``git grep``
    over a full 1C config (tens of thousands of files) completes in well under a
    second, so 30s is a generous ceiling that still bounds a pathological regex
    or a frozen filesystem. Invalid values fall back to 30.
    """
    try:
        return max(1, int(os.environ.get("RLM_GIT_SEARCH_TIMEOUT", "30")))
    except (ValueError, TypeError):
        return 30


# Leading magic that turns a pathspec into a git "magic" pathspec (e.g. ``:/``
# escapes to repo root, ``:(top)`` likewise). User-supplied ``path`` must never
# carry these — see _sanitize_grep_path.
_PATHSPEC_MAGIC_PREFIXES = (":(", ":/", ":!", ":^")
_FILE_EXT_RE = re.compile(r"^[A-Za-z0-9_+-]+$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# git pathspec glob metacharacters — rejected in a user ``path`` so the filter
# stays a literal subtree/file and can't silently widen (e.g. ``CommonModules*``).
_PATH_GLOB_CHARS = frozenset("*?[]")


def _sanitize_grep_path(path: str | None) -> str | None:
    r"""Normalise a user-supplied ``path`` filter into a safe git pathspec base.

    Returns:
      * ``""`` — input was empty/unset → no path filter (search whole config).
      * a cleaned POSIX path (no leading/trailing ``/``) — valid directory/file
        filter.
      * ``None`` — input was **non-empty but malformed/unsafe**; caller must
        surface an error rather than silently widening the search to the whole
        config (or, worse, escaping ``base_path`` to the repo root).

    Internal backslashes are **normalised to ``/``** up-front (so
    ``CommonModules\Foo`` is accepted as ``CommonModules/Foo``), then the same
    checks apply as for POSIX input. A *leading* slash or backslash is rejected
    before normalisation: on Windows either roots the path at the current drive,
    and POSIX ``/x`` is absolute as well. None may be silently re-read as a
    relative config subtree. Rejected (→ ``None``):
    pathspec magic (``:/``, ``:(...)``, leading ``:``), rooted / UNC /
    network-absolute paths (``/CommonModules``, ``\CommonModules`` or
    ``\\server\share\X``), drive prefixes
    (``C:\...`` → ``C:/...`` → caught), ``..``/``.``
    segments (``a\..\b`` too), internal empty segments (``a//b``), glob
    NUL (не может быть частью пути ОС и отклоняется ``subprocess``), glob-
    metacharacters (``* ? [ ]`` — ``path`` is a **literal** subtree/file filter, so
    a glob would silently widen it past the documented contract), and inputs that
    collapse to empty after stripping surrounding slashes (``"/"``, ``"///"``) —
    the latter being non-empty intent that we refuse to reinterpret as "whole
    config".
    """
    raw = (path or "").strip()
    if not raw:
        return ""  # unset → no filter
    if "\x00" in raw:
        return None  # subprocess rejects embedded NUL; classify it as a bad filter, not a git failure
    if raw.startswith(("\\", "/")):
        # Both ``\CommonModules`` and ``/CommonModules`` express rooted input on
        # Windows. Normalising/stripping first would reinterpret either as the relative
        # subtree ``CommonModules``. This also rejects UNC and POSIX-absolute input;
        # the post-normalisation ``//`` guard remains as defence in depth.
        return None
    # Normalise Windows separators BEFORE the magic/drive/glob/'..' checks (#4).
    # A literal ``path=`` is often copied from a Windows path (``CommonModules\Foo``);
    # hard-rejecting any ``\`` made the adjacent replace dead code and surfaced an
    # error instead of filtering. ``C:\...`` still collapses to ``C:/...`` and is
    # caught by ``_DRIVE_RE``; ``a\..\b`` still trips the ``..`` segment guard.
    raw = raw.replace("\\", "/")
    if raw.startswith("//"):
        # UNC / network-absolute input (``\\server\share\X`` → ``//server/share/X``).
        # The strip('/') below would erase the absolute marker and silently re-read it
        # as the relative subtree ``server/share/X`` — a misleading empty search instead
        # of an error. Reject explicitly (checked AFTER the backslash normalisation so
        # ``\\``, ``//`` and mixed ``/\`` all collapse into this one guard).
        return None
    if raw.startswith(_PATHSPEC_MAGIC_PREFIXES) or raw.startswith(":"):
        return None
    cleaned = raw.strip("/")
    if not cleaned:
        return None  # non-empty input that was all slashes ("/", "///")
    if _DRIVE_RE.match(cleaned):
        return None  # absolute Windows path (C:/...)
    if any(c in _PATH_GLOB_CHARS for c in cleaned):
        return None  # glob metachar → would silently widen the literal filter
    for seg in cleaned.split("/"):
        if seg in ("", "..", "."):
            return None  # internal empty (a//b), parent escape, or '.'
        if seg.startswith(":"):
            return None
    return cleaned


def _sanitize_grep_file_types(file_types) -> list[str] | None:
    """Normalise a user-supplied ``file_types`` filter into a list of extensions.

    Accepts a comma-separated string (``"bsl,xml"``) or an iterable of strings.
    Returns:
      * ``[]`` — empty/unset → no type filter.
      * a list of bare extensions (no leading dot) — valid filter.
      * ``None`` — at least one extension is invalid (contains anything outside
        ``[A-Za-z0-9_+-]``). We reject the whole call rather than silently
        dropping the bad extension, because a silent drop could empty the filter
        and unexpectedly widen the search.
    """
    raw = file_types or ""
    if isinstance(raw, str):
        items = [t.strip() for t in raw.split(",")]
    else:
        items = [str(t).strip() for t in raw]
    items = [t for t in items if t]
    if not items:
        return []  # unset → no filter
    out: list[str] = []
    for t in items:
        if not _FILE_EXT_RE.match(t):
            return None  # invalid extension → error, no silent drop
        out.append(t)
    return out


def _sanitize_grep_excludes(exclude_path) -> list[str] | None:
    """Normalise a user-supplied ``exclude_path`` filter into a list of literal
    subtrees/files to drop from the search.

    Accepts a comma-separated string (``"Forms,Templates"``) or an iterable of
    strings. Returns:
      * ``[]`` — empty/unset → no exclusion.
      * a list of cleaned literal paths (no leading/trailing ``/``) — valid.
      * ``None`` — at least one element is malformed/unsafe. We reject the whole
        call rather than silently dropping the bad element, because a silent drop
        could widen the result set past what the caller asked to exclude.

    Each element runs through :func:`_sanitize_grep_path` (same safety rules:
    backslashes are normalised to ``/``; pathspec magic, drive prefixes,
    ``..``/``.``, glob metachars are all rejected). The input stays **literal** —
    glob is used only internally, by :func:`_git_grep`, to expand each name into
    an "at any depth" exclusion.
    """
    raw = exclude_path or ""
    if isinstance(raw, str):
        items = [t.strip() for t in raw.split(",")]
    else:
        items = [str(t).strip() for t in raw]
    items = [t for t in items if t]
    if not items:
        return []  # unset → no exclusion
    out: list[str] = []
    for it in items:
        cleaned = _sanitize_grep_path(it)  # reuse the same safety rules as ``path``
        if not cleaned:  # None (malformed) or "" (empty) — both invalid for exclude
            return None
        out.append(cleaned)
    return out


# Пофайловый потолок `git grep -m` — ЕДИНЫЙ источник истины для backend-а и для
# публичной диагностики `git_search._meta.per_file_cap`. Разъехавшись, они
# сообщали бы агенту не тот предел, который реально срезал строки.
_GIT_GREP_DEFAULT_MAX_PER_FILE = 50


def _classify_grep_path(base_path: str, san_path: str) -> str:
    """Трёхзначная классификация узла: ``file`` | ``directory`` | ``indeterminate``.

    Обход КОМПОНЕНТНЫЙ и останавливается на ПЕРВОМ reparse-point. Одного
    ``lstat(base/san_path)`` мало: junction на offline UNC В СЕРЕДИНЕ пути висит
    дольше git-таймаута, а ``Path.is_file()`` вдобавок глотает ``OSError`` и
    отвечает ``False`` там, где ответа нет вовсе.

    ``indeterminate`` объединяет reparse-point, отсутствующий узел, конечный
    symlink и узел, недоступный для ``lstat``. Оно ведёт себя как ``file``, а НЕ
    как ``directory``: именно в этом состоит починка файла ПОД junction. Ложным
    утверждением это не становится — ``file_type_mismatch`` выдаётся только на
    ДОКАЗАННОМ файле, а корректность широкой ветки держит постфильтр.
    """
    parts = [p for p in san_path.split("/") if p and p != "."]
    if not parts:
        return "directory"
    cur = os.path.abspath(base_path)
    last = len(parts) - 1
    for i, part in enumerate(parts):
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except OSError:
            return "indeterminate"
        if os.name == "nt" and getattr(st, "st_reparse_tag", 0):
            # На Windows `is_symlink()` для junction ЛОЖЕН, поэтому смотрим тег.
            return "indeterminate"
        if stat.S_ISLNK(st.st_mode):
            return "indeterminate"
        if stat.S_ISREG(st.st_mode):
            # Обычный файл. Последний компонент — ДОКАЗАН файл; не последний —
            # спускаться некуда, значит доказать нечего.
            return "file" if i == last else "indeterminate"
        if stat.S_ISDIR(st.st_mode):
            if i == last:
                return "directory"
            continue
        return "indeterminate"
    return "directory"


def _git_grep_counts(
    base_path: str,
    pattern: str,
    *,
    literal_files: list[str],
    timeout: int | None = None,
) -> dict[str, int] | None:
    """``git grep -c`` по ТОЧНОМУ списку файлов → ``{rel_path: число строк}``.

    Отдельная функция, а не режим ``_git_grep``: там выдача построчная, и на
    частом паттерне по 23 тысячам файлов она дала бы миллионы строк в память —
    ровно тот отказ (``MemoryError``), ради которого ``count_matches`` и заведён.
    ``-c`` печатает ОДНУ строку на совпавший файл, то есть выход ограничен числом
    файлов.

    ``None`` — настоящий отказ (git недоступен, rc≥2, таймаут); ``{}`` — ноль
    совпадений. Caller обязан различать: на ``None`` он идёт Python-веткой.
    """
    if not literal_files:
        return {}
    if not isinstance(pattern, str) or not pattern or "\n" in pattern or "\x00" in pattern:
        return None
    cmd = _git_base_cmd(base_path)
    if cmd is None:
        return None
    # Те же два флага доверенной ветки, что у `_git_grep(literal_files=...)`:
    # список сформировал сам сервер, и «искать ровно в этих файлах» не должно
    # зависеть ни от .gitignore, ни от `*.bsl binary` в .gitattributes.
    grep_cmd = [
        *cmd,
        "grep",
        "--untracked",
        "--no-color",
        "--no-exclude-standard",
        "--text",
        "-c",
        "-F",
        "-e",
        pattern,
        "--",
        *[f":(literal){f}" for f in literal_files],
    ]
    try:
        r = run_git(grep_cmd, timeout=timeout if timeout is not None else _git_grep_timeout())
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        logger.info("_git_grep_counts: %s", type(exc).__name__)
        return None
    if r.returncode == 1:
        return {}
    if r.returncode != 0:
        logger.info("_git_grep_counts: rc=%d", r.returncode)
        return None
    out: dict[str, int] = {}
    for line in (r.stdout or "").splitlines():
        rel, sep, count = line.rpartition(":")
        if not sep:
            continue
        try:
            out[rel] = int(count)
        except ValueError:
            continue
    return out


def _git_grep(
    base_path: str,
    pattern: str,
    *,
    path: str | None = None,
    file_types=None,
    exclude_path: str | None = None,
    literal_files: list[str] | None = None,
    regex: bool = False,
    ignore_case: bool = False,
    mode: str = "lines",
    max_results: int = 200,
    max_per_file: int = _GIT_GREP_DEFAULT_MAX_PER_FILE,
    include_truncation_sentinel: bool = False,
    timeout: int | None = None,
    err: dict | None = None,
    scope: dict | None = None,
) -> list[dict] | None:
    """Run a single ``git grep`` over the work tree at *base_path*.

    The one and only place that shells out to ``git grep``. Searches the working
    tree (tracked files as they are on disk, including uncommitted edits) plus
    untracked files (``--untracked``).

    **Ignore/binary semantics differ by branch, and the difference is deliberate:**

    * the general (*path*/*file_types*) branch keeps ``-I`` and honours
      ``.gitignore`` — for a whole-tree search, skipping ignored and
      binary-classified files is documented behaviour;
    * the trusted ``literal_files`` branch adds ``--no-exclude-standard`` and uses
      ``--text`` instead of ``-I``. There the file list is an exact set the server
      built from its own catalogue, so "search exactly these files" must not depend
      on ``.gitignore`` or on ``*.bsl binary`` in ``.gitattributes``: a silent skip
      there is a lost hit that the Python fallback would no longer re-read either.

    Parameters:
      * *pattern* — literal substring (default) or POSIX ERE when *regex* is True.
        ``-F``/``-E`` only; ``-P``/PCRE is avoided (optional git build feature).
      * *path* / *file_types* — scoped pathspec filter (composed as
        ``{path}/*.{ext}`` so multiple file types don't OR-leak outside *path*).
      * *exclude_path* — comma-separated list of **literal** directory/file names
        to drop from the search. Each name is expanded to an "at any depth"
        exclusion via ``:(glob,exclude)**/{name}/**`` (dir contents) plus
        ``:(glob,exclude)**/{name}`` (the node itself), so a nested ``Forms`` is
        excluded just like a top-level one. Applied only on the *path*/*file_types*
        (non-``literal_files``) branch; a malformed element → ``None`` (whole call
        fails rather than silently widening). When the positive scope is the whole
        config, an explicit ``.`` is added so git has a positive set to subtract from.
      * *literal_files* — a trusted, exact list of base-relative files (from the
        index) to restrict the search to; passed via ``:(literal)`` magic so a
        filename containing ``*`` or ``:`` can't act as a glob. When provided,
        *path*/*file_types* are ignored. An empty list returns ``[]`` (nothing to
        search) rather than widening to the whole config.
      * *mode* — ``"lines"`` → ``[{file, line, text}]``; ``"files"`` → ``[{file}]``.
      * *max_results* — hard cap on returned records.
      * *max_per_file* — per-file match cap (``-m``), anti-noise for heavy files
        (lines mode only). Git is actually run with ``-m max_per_file + 1``: the
        extra probe line is dropped from the result but raises the truncation
        flag, so hitting the per-file cap stops being indistinguishable from an
        honest "that's all there was". ``max_per_file=0`` disables the cap and the
        probe alike.
      * *include_truncation_sentinel* — when True and the result was capped **by
        either cap** (per-file OR global *max_results*), the last element is
        ``{"_truncated": True, "shown": N}`` where ``N`` is the number of ordinary
        rows after both slices. Kept False for ``safe_grep`` whose strict
        ``[{file, line, text}]`` contract internal callers rely on.

    Returns a list of dicts, or **``None``** on a real failure (git unavailable,
    rc≥2, timeout, or a malformed filter). ``None`` is distinct from ``[]`` (zero
    matches) so the caller can report "search failed" rather than "nothing found".

      * *err* — optional out-channel: on failure it is filled with the REASON
        (``{"kind": ...}``, plus ``rc``/``stderr`` for ``kind="rc"``). Without it a
        bare ``None`` collapses "git is down" and "git rejected YOUR pattern" into
        one outcome, and the caller can only GUESS which — that guess is exactly how
        a malformed regex ended up reported as a git failure. Guessing is also why a
        Python-side pre-check cannot close the gap: ``git grep -E`` speaks POSIX ERE,
        so ``(?=a)``/``(?P<x>a)`` compile fine in Python yet git exits 128 with
        "Invalid preceding regular expression". Let git say what is wrong — its own
        message names both the pattern and the reason. Populating *err* changes no
        return value, so existing callers are unaffected.

      * *scope* — второй out-канал, симметричный *err* и такой же ВНУТРЕННИЙ (в
        ответ агенту не попадает, в контракт ``git_search`` не входит). Заполняется
        на ветке ``path`` + ``file_types``: ``path_kind`` ∈
        ``{"file","directory","indeterminate"}`` и ``literal_applied: bool``.
        Без него обёртка не может отличить «узел не доказан» от «доказанный
        каталог, в котором таких файлов нет»: успешный ПУСТОЙ ответ уходит из
        ``rc == 1`` прямым ``return []`` и никакой классификации не несёт, а ``err``
        заполняется только на отказе. Канал берётся из ТОЙ ЖЕ единственной
        классификации и заполняется ДО ``run_git`` — тогда он годен и на ветке
        отказа, и второго ``lstat`` в обёртке не появляется.
    """

    def _fail(kind: str, **extra) -> None:
        if err is not None:
            err.clear()
            err.update(kind=kind, **extra)
        return None

    if mode not in ("lines", "files"):
        return _fail("bad_mode", mode=mode)
    if not isinstance(pattern, str) or pattern == "":
        return _fail("bad_pattern", reason="empty")
    # Multi-pattern guard: a NL/NUL in the pattern makes git treat it as several
    # ``-e`` patterns (unexpected OR-search). Not supported in v1 → error.
    if "\n" in pattern or "\x00" in pattern:
        return _fail("bad_pattern", reason="newline_or_nul")

    cmd = _git_base_cmd(base_path)
    if cmd is None:
        return _fail("no_git")

    # Build pathspecs.
    # Множество расширений постфильтра. Не None ТОЛЬКО когда добавлен `:(literal)`,
    # то есть ровно тогда, когда git может отдать потомков узла в обход `file_types`.
    postfilter_exts: set[str] | None = None
    if literal_files is not None:
        if not literal_files:
            return []  # explicit empty candidate set → nothing to search
        # literal_files is an exact, trusted set → exclude_path does not apply here
        # (it is sanitised/applied only on the path/file_types branch below).
        pathspecs = [f":(literal){f}" for f in literal_files]
    else:
        san_path = _sanitize_grep_path(path)
        if san_path is None:
            return _fail("bad_pathspec", arg="path")  # malformed path filter
        exts = _sanitize_grep_file_types(file_types)
        if exts is None:
            return _fail("bad_pathspec", arg="file_types")  # malformed file_types
        exclude_specs = _sanitize_grep_excludes(exclude_path)
        if exclude_specs is None:
            # malformed exclude filter → error, not silent widening
            return _fail("bad_pathspec", arg="exclude_path")
        if san_path and exts:
            # v1.37.0. `{san_path}/*.{ext}` работает для КАТАЛОГА, но для ФАЙЛА даёт
            # `…/Module.bsl/*.bsl` — не совпадает ни с чем, rc==1 → `[]`, то есть
            # МОЛЧАЛИВЫЙ ноль, неотличимый от честного.
            #
            # Классификация ТРЁХЗНАЧНАЯ, и третье значение здесь не роскошь:
            # `:(literal)<каталог>` заставил бы git прочитать ВСЁ поддерево по ВСЕМ
            # типам (проверено: у каталога `target.bsl` он вернул и `ok.bsl`, и
            # `leak.xml`), а Python фильтрует уже готовый stdout — на `Vendor/archive.bsl`
            # с десятками тысяч XML это регрессия СТОИМОСТИ на КОРРЕКТНОМ запросе.
            # Поэтому ДОКАЗАННЫЙ каталог идёт прежней, побайтно той же веткой.
            pathspecs = [f"{san_path}/*.{ext}" for ext in exts]
            path_kind = _classify_grep_path(base_path, san_path)
            suffix = san_path.rsplit("/", 1)[-1].rsplit(".", 1)
            suffix_lower = suffix[1].lower() if len(suffix) == 2 else ""
            exts_lower = {e.lower() for e in exts}
            if path_kind == "file" and suffix_lower not in exts_lower:
                # Утверждение делается только там, где ФС его доказала. Пустой
                # суффикс — тоже несовпадение: файл без расширения не входит ни в
                # один `file_types`.
                if scope is not None:
                    scope.clear()
                    scope.update(path_kind=path_kind, literal_applied=False)
                return _fail("file_type_mismatch", path=san_path, file_types=sorted(exts))
            literal_applied = path_kind != "directory" and suffix_lower in exts_lower
            if literal_applied:
                # Дубли исключены: git отдаёт файл ОДИН раз независимо от числа
                # совпавших pathspec (проверено).
                pathspecs.append(f":(literal){san_path}")
                postfilter_exts = exts_lower
            if scope is not None:
                scope.clear()
                scope.update(path_kind=path_kind, literal_applied=literal_applied)
        elif exts:
            pathspecs = [f"*.{ext}" for ext in exts]
        elif san_path:
            pathspecs = [san_path]
        else:
            pathspecs = []  # whole config
        # Exclude zones: literal names expanded to "any depth" via glob pathspec.
        # A magic-free ``:(exclude)Forms`` anchors at the repo root and would NOT
        # drop a nested ``*/Forms/*``; ``:(glob,exclude)**/Forms/**`` does. Git's
        # exclude magic only subtracts from a positive set, so when the scope is
        # the whole config (no positive pathspec) add an explicit ``.`` first.
        if exclude_specs:
            if not pathspecs:
                pathspecs = ["."]
            for e in exclude_specs:
                pathspecs.append(f":(glob,exclude)**/{e}/**")  # dir contents, any depth
                pathspecs.append(f":(glob,exclude)**/{e}")  # file/dir node, any depth

    output_flag = "-l" if mode == "files" else "-n"
    grep_cmd = [*cmd, "grep", "-z", "--untracked", "--no-color"]
    if literal_files is not None:
        # ДОВЕРЕННЫЙ ТОЧНЫЙ набор: список сформировал сам сервер из своего каталога,
        # и «искать ровно в этих файлах» не должно зависеть ни от .gitignore
        # (``--untracked`` молча пропускает игнорируемые тем же rc=0, после чего
        # Python-ветка эти пути уже не читает), ни от ``*.bsl binary`` в
        # .gitattributes (``-I`` так же молча пропускал бы валидный текстовый BSL).
        grep_cmd += ["--no-exclude-standard", "--text"]
    else:
        grep_cmd.append("-I")
    grep_cmd.append(output_flag)
    if ignore_case:
        grep_cmd.append("-i")
    # Probe ``max_per_file + 1``: с ровно ``max_per_file`` упор в per-file cap
    # неотличим от честного «столько и было», и 51 совпадение в одном файле при
    # общем max_results=200 возвращалось как 50 строк БЕЗ признака усечения.
    per_file_probe = mode == "lines" and bool(max_per_file) and max_per_file > 0
    if per_file_probe:
        grep_cmd += ["-m", str(max_per_file + 1)]
    grep_cmd.append("-E" if regex else "-F")
    grep_cmd += ["-e", pattern, "--", *pathspecs]

    t = timeout if timeout is not None else _git_grep_timeout()
    try:
        r = run_git(grep_cmd, timeout=t)
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        # В лог — только класс исключения: argv несёт repo path и grep-pattern.
        # Agent-facing ``detail`` остаётся прежним.
        logger.info("_git_grep: %s", type(exc).__name__)
        kind = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "spawn_failed"
        return _fail(kind, detail=f"{type(exc).__name__}: {exc}")

    rc = r.returncode
    if rc == 1:
        return []  # no matches — not an error
    if rc != 0:
        # git ЗАПУСТИЛСЯ и сам объяснил, что не так (битый ERE → rc=128 + "Invalid preceding
        # regular expression" / "unmatched ( for expression group"). Его вердикт точнее любой
        # эвристики на нашей стороне: он называет и pattern, и причину.
        # rc — контролируемое число; сырой stderr git содержит и pattern, и пути,
        # поэтому в server.log он не попадает (агенту отдаётся как прежде).
        logger.info("_git_grep: rc=%d", rc)
        return _fail("rc", rc=rc, stderr=(r.stderr or "")[:500])

    stdout = r.stdout or ""
    results: list[dict] = []
    # Единый внутренний флаг усечения: per-file ИЛИ global. Публичная обёртка
    # снимает sentinel и переносит значение в ``truncated``.
    capped_per_file = False
    capped_global = False
    capped_files: set[str] = set()
    per_file_counts: dict[str, int] = {}

    def _outside_file_types(f: str) -> bool:
        """Постусловие выдачи: НИ ОДНА строка не выходит за ``file_types``.

        Это не догадка о состоянии ФС, а ограничение РЕЗУЛЬТАТА. `:(literal)<путь>`
        рекурсивно захватывает потомков, если узел между `lstat` и `run_git`
        оказался каталогом, — и гонка file→directory после фильтра даёт РОВНО тот
        же ответ, что честный поиск по каталогу. Поэтому отдельная причина отказа
        (`path_changed`) не нужна и не заводится: повторный `lstat` был бы той же
        гонкой, только сдвинутой.

        Регистр складывается намеренно и только в эту сторону: звёздочный `*.bsl` у
        git регистроЗАВИСИМ (проверено — `Foo.BSL` им не находится), поэтому строки
        звёздочной ветки проходят фильтр ВСЕГДА, а регистронезависимость может лишь
        СОХРАНИТЬ строку, никогда не отбросить.
        """
        if postfilter_exts is None:
            return False
        tail = f.rsplit("/", 1)[-1].rsplit(".", 1)
        return len(tail) != 2 or tail[1].lower() not in postfilter_exts

    if mode == "files":
        # ``-l -z`` → NUL-separated paths (printed verbatim).
        for f in stdout.split("\x00"):
            if f and not _outside_file_types(f):
                results.append({"file": f})
    else:
        # ``-n -z`` → records ``path \0 lineno \0 text`` separated by the file's
        # line terminator. Split on ``\n``; ``.strip()`` removes the trailing
        # ``\r`` left by CRLF files (and any surrounding whitespace).
        for record in stdout.split("\n"):
            if not record:
                continue
            parts = record.split("\x00", 2)
            if len(parts) != 3:
                continue
            f, lineno, text = parts
            try:
                ln = int(lineno)
            except ValueError:
                continue
            # Фильтр стоит ДО per-file-счётчиков, ДО среза max_results и ДО
            # sentinel — иначе `shown` / `files_capped` назвали бы отброшенный файл.
            if _outside_file_types(f):
                continue
            if per_file_probe:
                seen = per_file_counts.get(f, 0) + 1
                per_file_counts[f] = seen
                if seen > max_per_file:
                    # Probe-строка: число обычных строк файла остаётся прежним
                    # (max_per_file), но упор теперь ВИДЕН.
                    capped_per_file = True
                    capped_files.add(f)
                    continue
            results.append({"file": f, "line": ln, "text": text.strip()})

    if len(results) > max_results:
        results = results[:max_results]
        capped_global = True
    if (capped_per_file or capped_global) and include_truncation_sentinel:
        results.append(
            {
                "_truncated": True,
                "shown": len(results),
                # Два потолка РАЗНЫЕ, и лечатся они разными аргументами. Слитый
                # в один булев признак, упор заставлял агента поднимать
                # max_results там, где он не помогает вовсе: на боевой выдаче
                # max_results=200 и max_results=5000 давали ОДНИ И ТЕ ЖЕ 183
                # строки (три файла ровно по 50).
                "per_file": capped_per_file,
                "global": capped_global,
                # Список ограничен здесь же: он уезжает в agent-facing ответ.
                "files_capped": sorted(capped_files)[:10],
                "files_capped_count": len(capped_files),
            }
        )
    return results


# ---------------------------------------------------------------------------
# IndexStatus enum
# ---------------------------------------------------------------------------
class IndexStatus(Enum):
    """Result of freshness check for an existing method index."""

    FRESH = "fresh"
    STALE = "stale"
    STALE_AGE = "stale_age"
    STALE_CONTENT = "stale_content"
    MISSING = "missing"


# Метка `index_status` для агента — stable machine-readable contract (codex round 16/22/24): явная карта
# IndexStatus→строка (FRESH.value — "fresh", наружу — "ok"); простые STALE/MISSING — "missing";
# незавершённая сборка — отдельным флагом. v1.45.0 (Д29): переехала из server.py, чтобы старт и
# get_index_info называли свежесть ОДНИМ правилом.
INDEX_STATUS_LABELS = {
    IndexStatus.FRESH: "ok",
    IndexStatus.STALE_AGE: "stale_age",
    IndexStatus.STALE_CONTENT: "stale_content",
}


def index_status_label(status: IndexStatus | None, *, reader_loaded: bool, incomplete: bool) -> str:
    """Метка свежести индекса (v1.45.0, Д29): ридер загружен — метка статуса (``ok``/``stale_age``/
    ``stale_content``); не загружен — ``incomplete`` при незавершённой сборке, иначе ``missing``."""
    if reader_loaded:
        return INDEX_STATUS_LABELS.get(status, "ok")
    return "incomplete" if incomplete else "missing"


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------
INDEX_ROOT_RULE_ENV = "RLM_INDEX_DIR"
INDEX_ROOT_RULE_CONFIG = "RLM_CONFIG_FILE"
INDEX_ROOT_RULE_DEFAULT = "по умолчанию"


def describe_index_root() -> tuple[Path, str]:
    """Return the index root **and** the label of the rule that produced it.

    Single source of truth for the precedence chain: :func:`get_index_dir_root`
    is a thin wrapper over it, and :func:`migrate_legacy_index_root` asks it
    instead of re-reading the environment with its own (previously divergent)
    truthiness test.

    Precedence (mirrors :func:`rlm_tools_bsl.cache._cache_base`):

    1. ``RLM_INDEX_DIR`` set to a non-blank value → that path verbatim
       (explicit user override). Surrounding whitespace is stripped first, so a
       blank value counts as "not set" instead of silently yielding ``Path(" ")``.
    2. ``RLM_CONFIG_FILE`` set → ``dirname(RLM_CONFIG_FILE)/index``. Fixes the
       Windows-service LocalSystem case where ``Path.home()`` resolves to
       ``system32/config/systemprofile``. Index lives under a dedicated
       ``index/`` subdir (not under ``cache/``) so cache cleanup never touches
       index data.
    3. Fallback → ``~/.cache/rlm-tools-bsl``.

    Note: BSL index directories (containing ``bsl_index.db``) are **not**
    subject to automatic cleanup by ``cleanup_stale_cache()``. Indexes are
    expensive to build and are managed manually via ``rlm_index(action='drop')``.
    """
    env_dir = os.environ.get("RLM_INDEX_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir.strip()), INDEX_ROOT_RULE_ENV
    config_override = os.environ.get("RLM_CONFIG_FILE")
    if config_override:
        return Path(config_override).parent / "index", INDEX_ROOT_RULE_CONFIG
    return Path.home() / ".cache" / "rlm-tools-bsl", INDEX_ROOT_RULE_DEFAULT


def get_index_dir_root() -> Path:
    """Return the root directory under which per-project BSL index folders live.

    Thin wrapper over :func:`describe_index_root` — see its docstring for the
    full precedence chain.
    """
    return describe_index_root()[0]


def index_root_diagnostics() -> list[str]:
    """Return human-readable remarks on how ``RLM_INDEX_DIR`` was applied.

    Computed **once at startup** (server start / CLI command), never on a hot
    path. Total by contract: any failure yields an empty list rather than
    breaking the caller.
    """
    try:
        raw = os.environ.get("RLM_INDEX_DIR")
        if raw is None:
            return []
        if not raw.strip():
            root, label = describe_index_root()
            return [f"RLM_INDEX_DIR задана пустым значением и не применяется; корень выбран по правилу {label}: {root}"]
        value = raw.strip()
        path = Path(value)
        if not path.is_absolute():
            return [
                f"RLM_INDEX_DIR задана относительным путем {value}; она считается "
                f"от текущего каталога процесса и резолвится в {path.resolve()}. "
                "Для запуска дочерним процессом MCP-клиента задавайте абсолютный путь"
            ]
        return []
    except Exception:  # pragma: no cover - diagnostics must never break a caller
        return []


def get_index_dir(base_path: str) -> Path:
    """Return the directory for storing BSL indexes.

    Resolves through :func:`get_index_dir_root` — see its docstring for the
    full precedence chain (RLM_INDEX_DIR → dirname(RLM_CONFIG_FILE)/index →
    home fallback). Index storage is never auto-cleaned.
    """
    return get_index_dir_root()


def migrate_legacy_index_root() -> int:
    """One-shot: migrate per-hash index subdirs from the legacy root.

    When ``RLM_CONFIG_FILE`` is set (Windows-service LocalSystem case fixed in
    v1.9.2), :func:`get_index_dir_root` returns a path different from the
    legacy ``~/.cache/rlm-tools-bsl``. Already-built indexes still live there
    and would otherwise be silently abandoned. This helper moves each subdir
    that contains ``bsl_index.db`` or ``method_index.db`` to the new root.

    Triggered only when ``RLM_INDEX_DIR`` did not win the precedence chain in
    :func:`describe_index_root` — i.e. unset or blank (otherwise the user
    explicitly chose a path and we do not touch anything). Idempotent:
    repeated calls are NOOP because the legacy dir is empty after the first
    successful run, or the target already exists.

    Returns the number of subdirectories successfully moved.
    """
    new_root, root_rule = describe_index_root()
    if root_rule == INDEX_ROOT_RULE_ENV:
        return 0

    legacy_root = Path.home() / ".cache" / "rlm-tools-bsl"

    try:
        if legacy_root.resolve() == new_root.resolve():
            return 0
    except OSError:
        if legacy_root == new_root:
            return 0

    if not legacy_root.exists() or not legacy_root.is_dir():
        return 0

    moved = 0
    try:
        entries = list(legacy_root.iterdir())
    except OSError as exc:
        logger.warning("migrate_legacy_index_root: cannot list %s: %s", legacy_root, exc)
        return 0

    for sub in entries:
        try:
            if not sub.is_dir():
                continue
            has_index = (sub / "bsl_index.db").exists() or (sub / "method_index.db").exists()
            if not has_index:
                continue
            target = new_root / sub.name
            if target.exists():
                logger.warning(
                    "migrate_legacy_index_root: target already exists, skipping: %s",
                    target,
                )
                continue
            new_root.mkdir(parents=True, exist_ok=True)
            try:
                sub.rename(target)
            except PermissionError as exc:
                logger.warning(
                    "migrate_legacy_index_root: permission denied, skipping %s: %s",
                    sub,
                    exc,
                )
                continue
            except OSError as exc:
                # Cross-device rename (errno 18 on POSIX, 17 on some Windows
                # configurations) → fall back to copy+remove via shutil.move.
                if exc.errno in (errno.EXDEV, 17):
                    try:
                        shutil.move(str(sub), str(target))
                    except Exception as exc2:
                        logger.warning(
                            "migrate_legacy_index_root: shutil.move failed for %s -> %s: %s",
                            sub,
                            target,
                            exc2,
                        )
                        continue
                else:
                    logger.warning(
                        "migrate_legacy_index_root: rename failed for %s -> %s: %s",
                        sub,
                        target,
                        exc,
                    )
                    continue
            logger.warning(
                "migrate_legacy_index_root: moved %s -> %s",
                sub,
                target,
            )
            moved += 1
        except Exception as exc:
            logger.warning(
                "migrate_legacy_index_root: unexpected error for %s: %s",
                sub,
                exc,
            )
            continue

    return moved


def _migrate_old_index_db(index_dir: Path) -> str:
    """One-time rename method_index.db → bsl_index.db (+ lock).

    Returns the actual DB filename to use ("bsl_index.db" or "method_index.db" as fallback).
    """
    new_db = index_dir / "bsl_index.db"
    old_db = index_dir / "method_index.db"
    if new_db.exists():
        return "bsl_index.db"
    if not old_db.exists():
        return "bsl_index.db"  # new installs
    try:
        old_db.rename(new_db)
    except OSError:
        # Another process may have already renamed it
        if new_db.exists():
            return "bsl_index.db"
        return "method_index.db"  # rename genuinely failed — use old file as-is
    # migrate lock file too
    old_lock = index_dir / "method_index.lock"
    new_lock = index_dir / "bsl_index.lock"
    if old_lock.exists():
        try:
            old_lock.rename(new_lock)
        except OSError:
            pass
    return "bsl_index.db"


def get_index_db_path(base_path: str) -> Path:
    """Return the full path to the index DB for a given base_path."""
    h = hashlib.md5(base_path.encode()).hexdigest()[:12]
    index_dir = get_index_dir(base_path) / h
    db_name = _migrate_old_index_db(index_dir)
    return index_dir / db_name


def _readonly_uri(db_path: str | Path) -> str:
    """URI SQLite, открывающий файл индекса только на чтение.

    В URI ``#`` начинает фрагмент, ``?`` — параметры, а ``%XX`` раскодируется, поэтому путь с такими символами
    без экранирования открывает другой файл или не открывается вовсе. Разделители и двоеточие диска остаются как есть.
    ``Path.as_uri()`` не подходит: сетевой путь он превращает в ``file://сервер/...``, а SQLite принимает
    в этом месте только пустое имя или ``localhost``."""
    return f"file:{quote(str(db_path), safe='/:' + os.sep)}?mode=ro"


# ---------------------------------------------------------------------------
# Freshness check
# ---------------------------------------------------------------------------
def _read_index_meta(db_path: Path) -> dict[str, str] | None:
    """Read index_meta table from SQLite. Returns None on any error."""
    try:
        conn = sqlite3.connect(_readonly_uri(db_path), uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        meta: dict[str, str] = {}
        for row in conn.execute("SELECT key, value FROM index_meta"):
            meta[row["key"]] = row["value"]
        return meta
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _meta_incomplete(meta: dict[str, str]) -> bool:
    """True ⇔ index_meta marks an UNFINISHED in-place build (``build_in_progress == "1"``).

    Strict ``== "1"`` (three states: key absent / ``"0"`` / ``"1"``): ``_read_index_meta``
    returns string values, so a naive ``bool(meta.get("build_in_progress"))`` would make
    ``"0"`` truthy and strand the index MISSING forever (codex round 13)."""
    return meta.get("build_in_progress") == "1"


def index_incomplete(db_path: str | Path) -> bool:
    """True ⇔ db_path is a partially-built (in-place) index that must not be used.

    Light read of ``index_meta`` only (no full IndexReader). None-safe (cross-review
    round 26): a missing / corrupt / locked db → ``_read_index_meta`` returns ``None`` →
    ``False`` here (existence/validity is the caller's own MISSING concern; without this
    guard ``_meta_incomplete(None)`` would ``AttributeError`` at no-stats / CLI info)."""
    meta = _read_index_meta(Path(db_path))
    return meta is not None and _meta_incomplete(meta)


def _check_age(meta: dict[str, str]) -> IndexStatus | None:
    """Return STALE_AGE if index exceeds max age, else None."""
    max_age_days = int(os.environ.get("RLM_INDEX_MAX_AGE_DAYS", "7"))
    built_at = meta.get("built_at")
    if built_at is not None:
        age_days = (time.time() - float(built_at)) / 86400
        if age_days > max_age_days:
            return IndexStatus.STALE_AGE
    return None


def file_matches_index_stat(full_path: Path, mtime: float | None, size: int | None) -> bool:
    """Совпадает ли файл на диске со строкой индекса: |Δmtime| ≤ 1,0 с и равный размер.

    Единое правило выборочной сверки (`content_sample_status`) и модуля без процедур
    (`get_module_outline`, v1.45.0). Нет файла или ошибка stat — не совпадает; строка без
    `mtime`/`size` — тоже (сверять нечего)."""
    if mtime is None or size is None:
        return False
    try:
        st = Path(full_path).stat()
    except OSError:
        return False
    return abs(st.st_mtime - mtime) <= 1.0 and st.st_size == size


def content_sample_check(db_path: Path, base_path: str) -> tuple[str, int]:
    """Выборочная сверка содержимого: (итог, число сверенных файлов).

    Итог — ``'ok'`` | ``'mismatch'`` (несовпадений больше ``max(1, n // 5)``) | ``'skipped'``
    (модулей меньше ``RLM_INDEX_SAMPLE_THRESHOLD``) | ``'unavailable'`` (ошибка SQLite или пустая
    выборка)."""
    sample_size = int(os.environ.get("RLM_INDEX_SAMPLE_SIZE", "5"))
    sample_threshold = int(os.environ.get("RLM_INDEX_SAMPLE_THRESHOLD", "30"))

    try:
        conn = sqlite3.connect(_readonly_uri(db_path), uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return "unavailable", 0

    try:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM modules").fetchone()
        total_modules = row["cnt"] if row else 0

        if total_modules < sample_threshold:
            return "skipped", 0

        rows = conn.execute(
            "SELECT rel_path, mtime, size FROM modules ORDER BY RANDOM() LIMIT ?",
            (sample_size,),
        ).fetchall()
    except sqlite3.Error:
        return "unavailable", 0
    finally:
        conn.close()

    if not rows:
        return "unavailable", 0

    base = Path(base_path)

    def _stat_check(r: sqlite3.Row) -> bool:
        """Return True if mismatch detected."""
        return not file_matches_index_stat(base / r["rel_path"], r["mtime"], r["size"])

    if len(rows) > 1:
        from concurrent.futures import ThreadPoolExecutor as _TP

        with _TP(max_workers=min(5, len(rows))) as pool:
            results = list(pool.map(_stat_check, rows))
        mismatches = sum(results)
    else:
        mismatches = 1 if _stat_check(rows[0]) else 0

    if mismatches > max(1, len(rows) // 5):
        return "mismatch", len(rows)
    return "ok", len(rows)


def content_sample_status(db_path: str | Path, base_path: str) -> str:
    """Итог выборочной сверки mtime/size: ``'ok'`` | ``'mismatch'`` | ``'skipped'`` | ``'unavailable'``.

    v1.45.0 (Р1): на ``stale_age`` сверка решает, авторитетен ли граф вызовов (совпала или не
    проводится из-за порога — авторитетен); ``index_status`` от неё не меняется."""
    return content_sample_check(Path(db_path), base_path)[0]


def _check_content_sample(db_path: Path, base_path: str) -> IndexStatus | None:
    """Sample random modules and compare mtime+size. Returns STALE_CONTENT or None."""
    return IndexStatus.STALE_CONTENT if content_sample_check(db_path, base_path)[0] == "mismatch" else None


def categories_changed_since(config_root: str, built_at: float, *, tolerance: float = 2.0) -> list[str]:
    """v1.46.0 (Д16, П3 — вариант V1): категории индекса (``_CATEGORY_RU`` — 33, в том числе подписки,
    функциональные опции, регламентные задания и определяемые типы, которых нет в ``METADATA_CATEGORIES``), чей
    каталог ``<config_root>/<категория>`` изменён позже ``built_at + tolerance`` — в нём добавлен или удалён объект
    либо перезаписан описатель (git checkout/pull пересоздаёт файлы: время каталога растёт и без изменения состава).

    Только ``stat`` каталогов по известным именам, без листинга (на боевых — доли миллисекунды на старт). Вложенную
    подсистему и модуль или форму, добавленные в СУЩЕСТВУЮЩИЙ объект, проверка не видит: меняется время каталога
    объекта, а не категории. Нет каталога или ошибка ``stat`` — пропуск. Отсортировано."""
    root = Path(config_root)
    changed: list[str] = []
    for category in _CATEGORY_RU:
        try:
            mtime = os.stat(root / category).st_mtime
        except OSError:
            continue
        if mtime > built_at + tolerance:
            changed.append(category)
    return sorted(changed)


def check_index_usable(
    db_path: str | Path,
    base_path: str,
) -> IndexStatus:
    """Lightweight freshness check for rlm_start (no rglob needed).

    Checks:
      1. File exists
      2. Age: RLM_INDEX_MAX_AGE_DAYS (default 7)
      3. Content sampling: random mtime+size on a small sample (default 5),
         skipped if index is younger than RLM_INDEX_SKIP_SAMPLE_HOURS (default 24)

    Structural drift (files added/removed) is NOT checked here — use
    check_index_strict() or compare format_info.bsl_file_count with
    index_meta bsl_count separately. v1.46.0: rlm_start отдельно сверяет состав категорий —
    ``categories_changed_since`` (``stat`` каталогов 33 категорий против ``built_at``).
    """
    db_path = Path(db_path)
    if not db_path.exists():
        return IndexStatus.MISSING

    meta = _read_index_meta(db_path)
    if meta is None:
        return IndexStatus.MISSING

    # --- Incomplete in-place build → strictly MISSING (codex round 10) ---
    # rlm_start opens a reader for FRESH/STALE_AGE/STALE_CONTENT but NOT for MISSING,
    # so a partial DB must read as MISSING (not STALE_*). `meta` is already in hand →
    # _meta_incomplete directly, no second connection (round 25). Checked FIRST.
    if _meta_incomplete(meta):
        return IndexStatus.MISSING

    # --- Age check ---
    age_status = _check_age(meta)
    if age_status is not None:
        return age_status

    # --- Skip sampling for young indexes ---
    skip_hours = int(os.environ.get("RLM_INDEX_SKIP_SAMPLE_HOURS", "24"))
    built_at = meta.get("built_at")
    if built_at is not None:
        age_hours = (time.time() - float(built_at)) / 3600
        if age_hours < skip_hours:
            return IndexStatus.FRESH

    # --- Content sampling (parallel stat) ---
    content_status = _check_content_sample(db_path, base_path)
    if content_status is not None:
        return content_status

    return IndexStatus.FRESH


def check_index_strict(
    db_path: str | Path,
    current_bsl_count: int,
    current_paths_hash: str,
    base_path: str,
) -> IndexStatus:
    """Full freshness check for CLI ``index info`` (requires rglob data).

    Checks:
      1. File exists
      2. Structural match: bsl_count + paths_hash
      3. Age: RLM_INDEX_MAX_AGE_DAYS (default 7)
      4. Content sampling: random mtime+size checks on a sample of files
    """
    db_path = Path(db_path)
    if not db_path.exists():
        return IndexStatus.MISSING

    meta = _read_index_meta(db_path)
    if meta is None:
        return IndexStatus.MISSING

    # --- Incomplete in-place build → MISSING ---
    # A mid-fail AFTER _write_meta could have written built_at/bsl_count/paths_hash;
    # without this guard strict would mistake the partial build for FRESH.
    if _meta_incomplete(meta):
        return IndexStatus.MISSING

    # --- Structural check ---
    stored_count = meta.get("bsl_count")
    stored_hash = meta.get("paths_hash")
    if stored_count is None or stored_hash is None:
        return IndexStatus.STALE

    if int(stored_count) != current_bsl_count or stored_hash != current_paths_hash:
        return IndexStatus.STALE

    # --- Age check ---
    age_status = _check_age(meta)
    if age_status is not None:
        return age_status

    # --- Content sampling ---
    content_status = _check_content_sample(db_path, base_path)
    if content_status is not None:
        return content_status

    return IndexStatus.FRESH


# Backward-compatible alias
check_index_freshness = check_index_strict


# ---------------------------------------------------------------------------
# Internal parsing helpers
# ---------------------------------------------------------------------------
def _scan_module(lines: list[str]):
    """Yield ``(lineno, code, strings)`` for each line, tracking string state.

    A single multi-line-aware pass over the module body that separates real code
    from string-literal content:

      - ``code``    — the line with string-literal content AND comments removed
                      (multi-line literals opened on a previous line contribute
                      nothing to ``code`` here — fixes false ``manager`` matches
                      on continuation lines like ``|Документы.X``);
      - ``strings`` — the list of string-literal fragments on this line (each
                      multi-line literal contributes one fragment per physical
                      line, so a matched metadata path keeps its real line).

    ``""`` inside a string is an escaped quote, not a terminator; ``//`` starts a
    comment only outside of a string.
    """
    in_string = False
    for lineno, raw in enumerate(lines, start=1):
        # v1.33.0: комментарий между строками-продолжениями многострочного литерала
        # 1С допускает, и состояние он НЕ меняет. Без этого правила закомментированный
        # конец запроса (`//|  Поле";`) закрывал бы литерал, и разбор рассинхронизировался
        # бы до конца модуля. См. mask_comments_and_strings в bsl_knowledge.
        if in_string and raw.lstrip().startswith("//"):
            yield lineno, "", []
            continue
        n = len(raw)
        # Быстрый путь: строка ВНЕ литерала, где нет кавычек, — это чистый код
        # (с возможным хвостом-комментарием). Ни одного посимвольного шага и ни
        # одной склейки. Так идёт большинство строк, и именно это делает скан
        # дешёвым на ЕРП-масштабе.
        if not in_string:
            q = raw.find('"')
            c = raw.find("//")
            if q < 0:
                yield lineno, (raw if c < 0 else raw[:c]), []
                continue
            if 0 <= c < q:  # комментарий начинается раньше литерала
                yield lineno, raw[:c], []
                continue

        # Медленный путь — та же машина состояний, но прыжками по str.find и
        # срезами вместо символ-за-символом (семантика идентична посимвольной
        # версии, покрыта тестом эквивалентности на боевых исходниках).
        i = 0
        code_parts: list[str] = []
        strings: list[str] = []
        seg_start = 0 if in_string else -1
        while i < n:
            if in_string:
                j = raw.find('"', i)
                if j < 0:
                    break  # литерал продолжается на следующей строке
                if j + 1 < n and raw[j + 1] == '"':
                    i = j + 2  # экранированная "" — остаёмся внутри литерала
                    continue
                strings.append(raw[seg_start:j])
                in_string = False
                seg_start = -1
                i = j + 1
            else:
                q = raw.find('"', i)
                c = raw.find("//", i)
                if q < 0 and c < 0:
                    code_parts.append(raw[i:])
                    break
                if q >= 0 and (c < 0 or q < c):
                    code_parts.append(raw[i:q])
                    in_string = True
                    seg_start = q + 1
                    i = q + 1
                else:
                    code_parts.append(raw[i:c])
                    break  # комментарий — остаток строки не код и не литерал
        if in_string:
            # литерал продолжается на следующей строке — отдаём накопленное здесь
            strings.append(raw[seg_start:])
        yield lineno, "".join(code_parts), strings


@functools.lru_cache(maxsize=1 << 16)
def _canonical_literal_ref(text: str) -> str:
    """``canonicalize_type_ref`` пути из строкового литерала. Функция чистая, а одни и те же пути
    повторяются по тысячам модулей: без кеша это треть времени разбора использований."""
    return canonicalize_type_ref(text)


def _extract_code_usages(
    lines: list[str],
) -> list[tuple[str, str | None, str, int]]:
    """Extract reverse code-usages of metadata objects from a .bsl module body.

    Source-aware light regex layer (see plan / docs/INDEXING.md). A single
    multi-line-aware scan (``_scan_module``) separates code from string content:
      - ``manager``  — collection accessor `Документы.X` / `Documents.X`, matched
        only on real *code* (string literals and comments removed, incl. across
        multi-line string literals).
      - ``ref_type`` — reference type in a *string literal*:
        `"ДокументСсылка.X"` (RU) or `"DocumentRef.X"` (EN, via canonicalize_type_ref).
      - ``query``    — metadata path in a *string literal* (query text):
        `Документ.X` and `Документ.X.Товары` (3rd segment of the path).
        Multi-line query literals are covered.
      - ``metadata`` (v1.47.0) — `Метаданные.<Коллекция>.X` / `Metadata.<Collection>.X` in *code*
        (the 16 managed collections, as for ``manager``; the head in any case); ``member`` — the next
        segment or ``None``. A collection method followed by a parenthesis
        (`Метаданные.Справочники.Найти(Имя)`) is not an object.
      - ``form`` (v1.47.0) — form path in a *string literal*: `<Вид>.X.Форма.<Имя>` (``member`` — form
        name), `<Вид>.X.Форма` (default form, ``member='Форма'``), `<Вид>.X.<Стандартная>` (closed list
        ``_STANDARD_FORM_NAMES``); such a path no longer yields ``query``.

    Returns list of ``(object_ref, member_path, usage_kind, line)`` where
    ``object_ref`` is canonical (e.g. ``Document.ПриобретениеТоваровУслуг``),
    ``member_path`` is the 3rd path segment for ``query``, the member after ``X.`` for
    ``manager``/``metadata`` (v1.47.0), the form name for ``form`` (else ``None``).
    Does NOT resolve local-variable types (`Док.Товары` is out of scope).
    """
    out: list[tuple[str, str | None, str, int]] = []

    for lineno, code, strings in _scan_module(lines):
        # manager / metadata — only on real code (no strings/comments, multiline-aware)
        if "." in code:
            for m in _CODE_MANAGER_RE.finditer(code):
                head = m.group(1).lower()
                canonical = _CODE_MANAGER_COLLECTIONS.get(head)
                if canonical:
                    # Голова через пробел после точки — тоже член цепочки (`Объект. Отчеты.Количество()`);
                    # скобка сразу за X — вызов, а не объект (`ПланыОбмена.ГлавныйУзел()`, см. `_CODE_METADATA_HEADS`).
                    if not _is_chain_member(code, m.start(1)) and not _LEADING_PAREN_RE.match(code, m.end(2)):
                        out.append((canonical + m.group(2), m.group(3) or None, "manager", lineno))
                elif head in _CODE_METADATA_HEADS and m.group(3):
                    md_canonical = _CODE_METADATA_COLLECTIONS.get(m.group(2).lower())
                    if (
                        md_canonical
                        and not _is_chain_member(code, m.start(1))
                        and not _LEADING_PAREN_RE.match(code, m.end(3))
                    ):
                        member = _CODE_MEMBER_AFTER_RE.match(code, m.end())
                        out.append((md_canonical + m.group(3), member.group(1) if member else None, "metadata", lineno))

        # ref_type / query — only inside string-literal content
        for content in strings:
            if "." not in content:
                continue
            for pm in _CODE_PATH_RE.finditer(content):
                g1, g2, g3 = pm.group(1), pm.group(2), pm.group(3)
                low = g1.lower()
                ru_ref = _RU_REFTYPE_TO_CANONICAL.get(low + ".")
                if ru_ref:
                    out.append((ru_ref + g2, None, "ref_type", lineno))
                    continue
                query_canon = _CODE_QUERY_COLLECTIONS.get(low)
                if query_canon:
                    # v1.47.0: путь формы — вид `form` (прежде — `query` с `member='Форма'`).
                    form = _literal_form_member(g3, content, pm.end())
                    if form:
                        out.append((query_canon + g2, form, "form", lineno))
                    else:
                        out.append((query_canon + g2, g3 or None, "query", lineno))
                    continue
                # v16 (Задача 10): `fold_case=False` СНЯТ — сборка приведена к той же
                # канонизации, что публичный поиск (регистронезависимой с v1.28).
                # Миграция оплачена бампом BUILDER_VERSION.
                #
                # РОСТА ПОЛНОТЫ релиз НЕ заявляет: замер на выборке 3000 файлов
                # боевой конфигурации дал НОЛЬ новых строк — английская ветка
                # `_CODE_QUERY_COLLECTIONS` уже регистронезависима (`g1.lower()`) и
                # срабатывает РАНЬШЕ, перехватывая каждое строчное английское имя
                # коллекции. Изменение закрывает расхождение КОНТРАКТОВ, а не
                # наблюдаемый дефект.
                #
                # Известная граница (пре-существующая, шум не фильтруется): тот же
                # регистронезависимый вход означает, что в таблицу попадает
                # JavaScript из строковых литералов — `Document.getElementById`,
                # `Document.body`. Масштаб 71 строка из 457 863 (0.02 %), и
                # неточный фильтр выбросил бы настоящие ссылки.
                en_ref = _canonical_literal_ref(f"{g1}.{g2}")
                if en_ref:
                    out.append((en_ref, None, "ref_type", lineno))
    return out


def _chunked(seq: list, size: int = 500):
    """Yield ``seq`` in chunks of at most ``size`` (SQLite variable-limit safe)."""
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _parse_procedures_from_lines(lines: list[str], *, masked: list[str] | None = None) -> list[dict]:
    """Parse procedure/function definitions from a list of lines.

    Multi-line signatures (``Процедура X(a, b,\n    c, d)``) are folded into a
    single logical line before the BSL_PATTERNS["procedure_def"] regex runs.
    ``end_line`` is computed from the ORIGINAL line list — ``КонецПроцедуры``
    always sits alone on its own row.

    Returns list of dicts: {name, type, line, end_line, is_export, params, loc, body_line}.
    ``body_line`` (v1.42.0) — 1-based первая строка тела после ВСЕЙ (в том числе многострочной)
    сигнатуры; в индекс не пишется.
    Здесь ``params`` — СЫРАЯ строка сигнатуры (build-time, хранится в TEXT-колонке).
    На helper-границе ``_split_params`` превращает её в list[str] для агента (v1.18.0).

    v1.33.0: и матч сигнатуры, и поиск ``КонецПроцедуры``, и решение о склейке идут
    по МАСКЕ (комментарии и содержимое строковых литералов погашены), а ``params``
    вырезается из ОРИГИНАЛА по смещениям маски — она посимвольно той же длины,
    поэтому строковый дефолт (``Знач Адрес = "http://x/y"``) сохраняется дословно.

    ``masked`` — готовая ``mask_comments_and_strings(lines)``, если вызывающий ее уже посчитал.
    """
    if masked is None:
        masked = mask_comments_and_strings(lines)
    merged_lines, merged_masked, line_map = _merge_proc_continuations_with_mask(lines, masked)
    total_merged = len(merged_lines)
    total_orig = len(lines)

    procedures: list[dict] = []
    m_idx = 0
    while m_idx < total_merged:
        m = _PROC_DEF_RE.search(merged_masked[m_idx])
        if not m:
            m_idx += 1
            continue

        original = merged_lines[m_idx]
        proc_type = m.group(1)
        proc_name = m.group(2)
        # params — из ОРИГИНАЛА по смещениям маски (см. докстринг).
        params = original[m.start(3) : m.end(3)].strip() if m.group(3) is not None else ""
        is_export = m.group(4) is not None and m.group(4).strip() != ""
        line_number = line_map[m_idx]  # 1-based original line

        # Body starts at the original line right after the merged signature row.
        next_start = line_map[m_idx + 1] if m_idx + 1 < total_merged else total_orig + 1
        scan_from = next_start - 1  # 0-based

        end_line: int | None = None
        for orig_idx in range(scan_from, total_orig):
            # По маске: строковый литерал "КонецПроцедуры" в начале строки обманул бы
            # заякоренный _PROC_END_RE и оборвал тело раньше времени.
            if _PROC_END_RE.search(masked[orig_idx]):
                end_line = orig_idx + 1
                break

        if end_line is None:
            current = {
                "name": proc_name,
                "type": proc_type,
                "line": line_number,
                "is_export": is_export,
                "end_line": total_orig,
                "params": params,
                "loc": total_orig - line_number + 1,
                "body_line": next_start,
            }
            procedures.append(current)
            break

        current = {
            "name": proc_name,
            "type": proc_type,
            "line": line_number,
            "is_export": is_export,
            "end_line": end_line,
            "params": params,
            "loc": end_line - line_number + 1,
            "body_line": next_start,
        }
        procedures.append(current)

        # Advance m_idx past the КонецПроцедуры line.
        # Find the merged index whose line_map start > end_line.
        new_m = m_idx + 1
        while new_m < total_merged and line_map[new_m] <= end_line:
            new_m += 1
        m_idx = new_m

    return procedures


# ---------------------------------------------------------------------------
# v17: запуск по имени (ФоновыеЗадания.Выполнить и обёртки БСП ДлительныеОперации)
# ---------------------------------------------------------------------------
# (получатели, методы, индекс аргумента с именем метода). Из этого ОДНОГО списка
# строятся регулярки извлечения и множество имён, исключаемых из receiver_unknown.
# Индексы — по сигнатурам БСП:
# ВыполнитьВФоне(ИмяПроцедуры, …), ВыполнитьФункцию(ПараметрыВыполнения, ИмяФункции, …),
# ВыполнитьПроцедуру(ПараметрыВыполнения, ИмяПроцедуры, …), …ВНесколькоПотоков(ИмяМетода, …),
# устаревшая ЗапуститьВыполнениеВФоне(ИдентификаторФормы, ИмяЭкспортнойПроцедуры, …).
_BACKGROUND_LAUNCHER_SPECS: tuple[tuple[tuple[str, ...], tuple[str, ...], int], ...] = (
    (("ФоновыеЗадания", "BackgroundJobs"), ("Выполнить", "Execute"), 0),
    (
        ("ДлительныеОперации",),
        ("ВыполнитьВФоне", "ВыполнитьФункциюВНесколькоПотоков", "ВыполнитьПроцедуруВНесколькоПотоков"),
        0,
    ),
    (("ДлительныеОперации",), ("ВыполнитьФункцию", "ВыполнитьПроцедуру", "ЗапуститьВыполнениеВФоне"), 1),
)
_BACKGROUND_LAUNCHER_RECEIVERS_CF: frozenset[str] = frozenset(
    receiver.casefold() for receivers, _methods, _arg_index in _BACKGROUND_LAUNCHER_SPECS for receiver in receivers
)
_BACKGROUND_LAUNCHER_CALLS_CF: frozenset[str] = frozenset(
    f"{receiver}.{method}".casefold()
    for receivers, methods, _arg_index in _BACKGROUND_LAUNCHER_SPECS
    for receiver in receivers
    for method in methods
)
# Маркер: разбор запусков только в файлах, где он есть (~5 % модулей ЕРП). Проверяется КАЖДЫЙ
# модуль сборки, поэтому это подстрочный поиск по casefold-тексту, а не безрегистровая
# альтернация регулярки (вчетверо дороже на ЕРП-масштабе). casefold — надмножество совпадений
# IGNORECASE-регулярок извлечения: префильтр не отбрасывает того, что нашли бы они.
_LAUNCH_MARKERS_CF: tuple[str, ...] = tuple(sorted(_BACKGROUND_LAUNCHER_RECEIVERS_CF))


def _has_launch_marker(text: str) -> bool:
    """В тексте есть имя получателя обертки запуска (без учета регистра)."""
    low = text.casefold()
    return any(marker in low for marker in _LAUNCH_MARKERS_CF)


def _find_all(text: str, needle: str):
    """Позиции всех вхождений ``needle`` в ``text``."""
    pos = text.find(needle)
    while pos >= 0:
        yield pos
        pos = text.find(needle, pos + 1)


_BACKGROUND_LAUNCHERS: tuple[tuple[re.Pattern[str], int], ...] = tuple(
    (
        re.compile(
            r"(?<![\w.])(?P<receiver>"
            + "|".join(map(re.escape, receivers))
            + r")\s*\.\s*(?:"
            + "|".join(map(re.escape, methods))
            + r")\s*\(",
            re.IGNORECASE,
        ),
        arg_index,
    )
    for receivers, methods, arg_index in _BACKGROUND_LAUNCHER_SPECS
)
_LITERAL_ARG_RE = re.compile(r'"((?:[^"\n]|"")*)"')
_IDENT_RE = re.compile(r"\w+")

# Чистые функции платформы: не переписывают переданную переменную и не меняют контекст
# модуля, поэтому значение адресата запуска не «убивают». Список намеренно короткий —
# функции, которые стоят в преамбулах запусков БСП; любой другой вызов непрозрачен.
_PURE_PLATFORM_FUNCS_CF: frozenset[str] = frozenset(
    n.casefold()
    for n in (
        "НСтр",
        "NStr",
        "СтрШаблон",
        "StrTemplate",
        "Формат",
        "Format",
        "Строка",
        "String",
        "Число",
        "Number",
        "Дата",
        "Date",
        "Булево",
        "Boolean",
        "ТипЗнч",
        "TypeOf",
        "Тип",
        "Type",
        "ЗначениеЗаполнено",
        "ValueIsFilled",
    )
)
# Формально ключевые слова, но исполняют произвольный код — значит, могут менять переменную.
_CODE_EXEC_KEYWORDS_CF: frozenset[str] = frozenset({"выполнить", "execute", "вычислить", "eval"})
_NEW_KEYWORDS_CF: frozenset[str] = frozenset({"новый", "new"})


def _has_opaque_call(code: str) -> bool:
    """В тексте (маска без строк и комментариев) есть вызов, способный изменить переменную.

    Непрозрачный — любой вызов метода (``Объект.Метод(``, ``Модуль.Метод(``) и голый вызов
    процедуры: тела вызываемого MVP не анализирует, параметры в 1С по умолчанию передаются по
    ссылке, а процедура модуля может менять его контекст. Не вызовы: скобки ключевых слов
    (``Если (``, ``Не (``), конструктор ``Новый X(`` и чистые функции платформы."""
    for m in _SIMPLE_CALL_RE.finditer(code):
        name_cf = m.group(1).casefold()
        j = m.start() - 1
        while j >= 0 and code[j].isspace():
            j -= 1
        if j >= 0 and code[j] == ".":
            return True  # метод объекта или модуля
        if name_cf in _CODE_EXEC_KEYWORDS_CF:
            return True
        if name_cf in _BSL_KEYWORDS_LOWER or name_cf in _PURE_PLATFORM_FUNCS_CF:
            continue
        k = j
        while k >= 0 and (code[k].isalnum() or code[k] == "_"):
            k -= 1
        if code[k + 1 : j + 1].casefold() in _NEW_KEYWORDS_CF:
            continue  # конструктор Новый X(…)
        return True
    return False


def _has_code_exec_call(code: str) -> bool:
    """Голый ``Выполнить(``/``Вычислить(`` — исполнение кода в контексте самой процедуры.

    Метод с тем же именем (``Запрос.Выполнить()``) код не исполняет. ``code`` — маска."""
    for m in _SIMPLE_CALL_RE.finditer(code):
        if m.group(1).casefold() not in _CODE_EXEC_KEYWORDS_CF:
            continue
        j = m.start() - 1
        while j >= 0 and code[j].isspace():
            j -= 1
        if j < 0 or code[j] != ".":
            return True
    return False


def _mentions_name(code: str, name_cf: str) -> bool:
    """Имя встречается в маске ``code`` целым словом, без учета регистра."""
    low = code.casefold()
    for pos in _find_all(low, name_cf):
        end = pos + len(name_cf)
        if pos > 0 and (low[pos - 1].isalnum() or low[pos - 1] == "_"):
            continue
        if end < len(low) and (low[end].isalnum() or low[end] == "_"):
            continue
        return True
    return False


def _call_may_rewrite(code: str, name_cf: str, is_local: Callable[[], bool]) -> bool:
    """Может ли вызов в маске ``code`` переписать переменную ``name_cf`` — адресат запуска.

    Непрозрачный вызов (``_has_opaque_call``) переписывает любую переменную, локальность которой
    не доказана: параметр (по ссылке он может быть синонимом переменной модуля), ``Перем``
    модуля, реквизит формы или объекта. Доказанно локальную переменную процедуры вызов
    переписывает, только получив ее аргументом (имя встречается в тексте вызова) либо исполнив
    код в контексте процедуры (``Выполнить``/``Вычислить``). ``is_local`` спрашивается лениво —
    только при непрозрачном вызове."""
    if not _has_opaque_call(code):
        return False
    if not is_local():
        return True
    return _mentions_name(code, name_cf) or _has_code_exec_call(code)


def _split_call_args(text: str, pos: int, need: int, limit: int = 2000) -> list[str] | None:
    """Первые ``need`` аргументов вызова, начиная сразу после '(' на ``pos``.

    ``text`` — маска с СОХРАНЁННЫМ содержимым строк (комментарии погашены): кавычки учитываются
    (``""`` внутри литерала — экранирование), скобки считаются вне литералов. Разбор кончается, как
    только ``need`` аргументов закрыты запятой верхнего уровня или парной ')', поэтому длина хвоста
    списка (длинные параметры после имени метода) роли не играет. ``None`` — нужные аргументы не
    закрылись в пределах ``limit`` символов (битый текст)."""
    depth, cur, args, in_str, i, end = 0, [], [], False, pos, min(len(text), pos + limit)
    while i < end:
        ch = text[i]
        if in_str:
            cur.append(ch)
            if ch == '"':
                if i + 1 < end and text[i + 1] == '"':
                    cur.append('"')
                    i += 2
                    continue
                in_str = False
        elif ch == '"':
            in_str = True
            cur.append(ch)
        elif ch in "([":
            depth += 1
            cur.append(ch)
        elif ch in ")]":
            if depth == 0:
                args.append("".join(cur))
                return args
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(cur))
            if len(args) >= need:
                return args
            cur = []
        else:
            cur.append(ch)
        i += 1
    return None


# Токены управления потоком для анализа достигающих присваиваний: граница оператора ';'
# и ключевые слова блоков. (?<![\w.]) — не член цепочки (`Объект.Цикл`), (?!\w) — целое слово.
_FLOW_TOKEN_RE = re.compile(
    r";|(?<![\w.])(ИначеЕсли|ElsIf|КонецЕсли|EndIf|Если|If|Тогда|Then|Иначе|Else|"
    r"КонецЦикла|EndDo|Для|For|Пока|While|Цикл|Do|КонецПопытки|EndTry|Попытка|Try|Исключение|Except|"
    r"Возврат|Return|Прервать|Break|Продолжить|Continue|ВызватьИсключение|Raise|Перейти|Goto)(?!\w)",
    re.IGNORECASE,
)
_FLOW_IF = frozenset({"если", "if"})
_FLOW_ELSIF = frozenset({"иначеесли", "elsif"})
_FLOW_ELSE = frozenset({"иначе", "else"})
_FLOW_ENDIF = frozenset({"конецесли", "endif"})
_FLOW_THEN = frozenset({"тогда", "then"})
_FLOW_LOOP = frozenset({"для", "for", "пока", "while"})
_FLOW_WHILE = frozenset({"пока", "while"})
_FLOW_DO = frozenset({"цикл", "do"})
_FLOW_ENDDO = frozenset({"конеццикла", "enddo"})
_FLOW_TRY = frozenset({"попытка", "try"})
_FLOW_EXCEPT = frozenset({"исключение", "except"})
_FLOW_ENDTRY = frozenset({"конецпопытки", "endtry"})
_FLOW_JUMP = frozenset(
    {"возврат", "return", "прервать", "break", "продолжить", "continue", "вызватьисключение", "raise"}
)
_FLOW_GOTO = frozenset({"перейти", "goto"})
_ASSIGN_HEAD_RE = re.compile(r"^\s*([^\W\d]\w*)\s*=")
_UNREACHABLE = object()
_NO_OPEN_JUMP = object()


def _join_reaching(states: list) -> object:
    """Слияние состояний ветвей: недостижимые не участвуют, неизвестное поглощает всё."""
    live = [s for s in states if s is not _UNREACHABLE]
    if not live:
        return _UNREACHABLE
    if any(s is None for s in live):
        return None
    out: list[str] = []
    for s in live:
        for v in s:
            if v not in out:
                out.append(v)
    return tuple(out)


def _literal_reaching_assignments(
    name: str,
    prior_keep_lines: list[str],
    *,
    target_local: Callable[[str], bool] | None = None,
) -> list[str] | None:
    """Литералы, ДОСТИГАЮЩИЕ позиции запуска для переменной ``name``; ``None`` — неизвестно.

    ``prior_keep_lines`` — маска тела (комментарии погашены, литералы целы) строго до позиции
    получателя запуска: завершённые строки и часть текущей. Малая transfer-функция по операторам:
    начальное состояние неизвестно; безусловное ``Имя = "литерал";`` заменяет множество значений,
    любое другое присваивание делает его неизвестным; в ``Если`` каждая ветвь считается от
    входного состояния и сливается на ``КонецЕсли`` (неявная пустая ветвь без ``Иначе``).
    Завершённый вызов, способный переписать переменную (``_call_may_rewrite``), переводит
    состояние в неизвестное. ``target_local(casefold-имя)`` — доказательство, что имя —
    локальная переменная процедуры (тогда ее переписывает только вызов, получивший ее
    аргументом, или исполнение кода); ``None`` — локальность не доказана. Цикл: внутри тела
    значение неизвестно (обратная дуга), после ``КонецЦикла`` — входное, если тело переменную не
    трогало. ``Попытка``: ветвь ``Исключение`` начинается с входного состояния, если тело
    попытки переменную не трогало. ``Возврат``/``Прервать``/``ВызватьИсключение`` делают остаток
    ветви недостижимым, но выражение самого ``Возврат``/``ВызватьИсключение`` вычисляется до
    перехода: запуск в нем достижим, а вызов в выражении завершенного перехода, способный
    переписать имя, переписывает его и для ``Исключение`` объемлющей ``Попытки``. Условие ``Пока``
    вычисляется на каждой итерации, а тело цикла лежит после позиции запуска: запуск в условии —
    неизвестно. ``Перейти`` и метки не поддержаны (``None``). Литералы возвращаются, только если
    ВСЕ достижимые состояния в позиции запуска известны."""
    keep_text = "\n".join(prior_keep_lines)
    full_text = "\n".join(mask_comments_and_strings(prior_keep_lines))
    if "~" in full_text:
        return None  # метки ~Метка: — неподдержанная управляющая форма
    name_cf = name.casefold()
    local_known: list[bool] = []

    def _is_local() -> bool:
        if not local_known:
            local_known.append(target_local is not None and bool(target_local(name_cf)))
        return local_known[0]

    def _rewrites(code: str) -> bool:
        return _call_may_rewrite(code, name_cf, _is_local)

    state: object = None
    frames: list[dict] = []
    header_kind: str | None = None
    header_text = ""
    pos = 0

    def _touch() -> None:
        for f in frames:
            if f["kind"] in ("loop", "try"):
                f["touched"] = True

    def _statement(seg_full: str, seg_keep: str) -> None:
        nonlocal state
        if state is _UNREACHABLE or not seg_full.strip():
            return
        m = _ASSIGN_HEAD_RE.match(seg_full)
        if m and m.group(1).casefold() == name_cf:
            lit = _LITERAL_ARG_RE.fullmatch(seg_keep[m.end() :].strip())
            state = (lit.group(1).replace('""', '"').strip(),) if lit else None
            _touch()
        elif _rewrites(seg_full):
            state = None
            _touch()

    def _header(seg_full: str, loop_var_check: bool) -> None:
        nonlocal state
        if state is _UNREACHABLE:
            return
        if _rewrites(seg_full):
            state = None
            _touch()
        if loop_var_check:
            words = seg_full.split()
            if words and words[0].casefold() in ("каждого", "each") and len(words) > 1:
                words = words[1:]
            if words and words[0].casefold() == name_cf:
                state = None  # переменная цикла
                _touch()

    # Состояние перед ОТКРЫТЫМ переходом: оператор ``Возврат <выражение>`` еще не закрыт к позиции
    # запуска — значит, запуск в его выражении, а оно вычисляется ДО перехода.
    jump_from: object = _NO_OPEN_JUMP
    for m in _FLOW_TOKEN_RE.finditer(full_text):
        seg_full = full_text[pos : m.start()]
        seg_keep = keep_text[pos : m.start()]
        pos = m.end()
        tok = (m.group(1) or ";").casefold()
        if jump_from is not _NO_OPEN_JUMP:
            # Сегмент сразу после перехода — его выражение, вычисленное ДО перехода: вызов, способный
            # переписать имя, переписывает его и для Исключение объемлющей Попытки.
            if jump_from is not _UNREACHABLE and _rewrites(seg_full):
                _touch()
            jump_from = _NO_OPEN_JUMP
        if header_kind is not None:
            header_text += seg_full
            if header_kind in ("if", "elseif") and tok in _FLOW_THEN:
                _header(header_text, False)
                if header_kind == "if":
                    frames.append({"kind": "if", "entry": state, "branches": [], "has_else": False})
                else:
                    frames[-1]["entry"] = state  # условие вычислено на пути, где прежние ложны
                header_kind, header_text = None, ""
                continue
            if header_kind in ("loop", "while") and tok in _FLOW_DO:
                _header(header_text, True)
                frames.append({"kind": "loop", "entry": state, "touched": False})
                if state is not _UNREACHABLE:
                    state = None  # обратная дуга: значение предыдущей итерации неизвестно
                header_kind, header_text = None, ""
                continue
            return None  # непарный заголовок — неподдержанная форма
        if tok == ";":
            _statement(seg_full, seg_keep)
            continue
        # Последний оператор перед ключевым словом блока может быть без ';'.
        _statement(seg_full, seg_keep)
        if tok in _FLOW_IF:
            header_kind = "if"
        elif tok in _FLOW_ELSIF:
            if not frames or frames[-1]["kind"] != "if":
                return None
            frames[-1]["branches"].append(state)
            state = frames[-1]["entry"]
            header_kind = "elseif"
        elif tok in _FLOW_ELSE:
            if not frames or frames[-1]["kind"] != "if":
                return None
            frames[-1]["branches"].append(state)
            frames[-1]["has_else"] = True
            state = frames[-1]["entry"]
        elif tok in _FLOW_ENDIF:
            if not frames or frames[-1]["kind"] != "if":
                return None
            f = frames.pop()
            branches = f["branches"] + [state]
            if not f["has_else"]:
                branches.append(f["entry"])
            state = _join_reaching(branches)
        elif tok in _FLOW_LOOP:
            header_kind = "while" if tok in _FLOW_WHILE else "loop"
        elif tok in _FLOW_ENDDO:
            if not frames or frames[-1]["kind"] != "loop":
                return None
            f = frames.pop()
            state = None if f["touched"] else f["entry"]
        elif tok in _FLOW_TRY:
            frames.append({"kind": "try", "entry": state, "touched": False, "in_except": False})
        elif tok in _FLOW_EXCEPT:
            if not frames or frames[-1]["kind"] != "try":
                return None
            f = frames[-1]
            f["try_end"] = state
            f["in_except"] = True
            state = None if f["touched"] else f["entry"]
        elif tok in _FLOW_ENDTRY:
            if not frames or frames[-1]["kind"] != "try":
                return None
            f = frames.pop()
            state = _join_reaching([f["try_end"], state]) if f["in_except"] else state
        elif tok in _FLOW_JUMP:
            jump_from = state
            state = _UNREACHABLE
        elif tok in _FLOW_GOTO:
            return None
        else:  # Тогда/Цикл вне заголовка — неподдержанная форма
            return None
    tail = full_text[pos:]
    if jump_from is not _NO_OPEN_JUMP:
        state = jump_from  # запуск — в выражении Возврат/ВызватьИсключение, переход после него
    if header_kind is not None:
        _header(header_text + tail, False)
        if header_kind == "while":
            state = None  # условие Пока повторяется: значение с прошлой итерации тела неизвестно
    elif state is not _UNREACHABLE and _rewrites(tail):
        # Незавершённый оператор с запуском: его присваивание ещё не выполнено, но вызовы
        # левее позиции запуска выполняются раньше него.
        state = None
    if state is None or state is _UNREACHABLE:
        return None
    return list(state)  # type: ignore[arg-type]


def _launch_arg_targets(
    arg: str,
    prior_keep_lines: list[str],
    *,
    target_local: Callable[[str], bool] | None = None,
) -> list[str] | None:
    """Статические значения аргумента: литерал либо ДОСТИГАЮЩИЕ вызова присваивания.

    ``prior_keep_lines`` заканчивается в позиции получателя вызова и включает часть его строки.
    Присваивание после вызова не может доказывать его адресат. ``None`` — есть хотя бы один путь
    с неизвестным значением."""
    a = arg.strip()
    m = _LITERAL_ARG_RE.fullmatch(a)
    if m:
        return [m.group(1).replace('""', '"').strip()]
    if not _IDENT_RE.fullmatch(a):
        return None
    return _literal_reaching_assignments(a, prior_keep_lines, target_local=target_local)


def _signature_tail(method: dict) -> int:
    """Строк хвоста многострочной сигнатуры после строки объявления (0 — однострочная)."""
    body_line = method.get("body_line")
    return max(0, body_line - method["line"] - 1) if body_line else 0


def _blank_signature_tail(body_lines: list[str], tail: int) -> list[str]:
    """Тело для разбора запусков: хвост сигнатуры заменен пустыми строками (нумерация та же)."""
    if tail <= 0:
        return body_lines
    return [""] * min(tail, len(body_lines)) + body_lines[tail:]


def _launch_edge(target: str) -> tuple[str, str | None] | None:
    """Форма адреса: 'Модуль.Метод' → (callee, None); 'Коллекция.X.Метод' → ('X.Метод', категория)."""
    parts = target.split(".")
    if not all(_IDENT_RE.fullmatch(p) for p in parts):
        return None
    if len(parts) == 2:
        return target, None
    if len(parts) == 3 and parts[0].casefold() in _CALL_MANAGER_COLLECTIONS:
        return f"{parts[1]}.{parts[2]}", _CALL_MANAGER_COLLECTIONS[parts[0].casefold()]
    return None


def _launch_call_targets(
    text_keep: str,
    pos: int,
    arg_index: int,
    prior_keep_lines: list[str],
    *,
    target_local: Callable[[str], bool] | None = None,
) -> list[str] | None:
    """Статические адресаты запуска: общий разбор для экстрактора и повторной классификации аудита.

    Литерал адресата от вычисления прочих аргументов не зависит — достаточно первых
    ``arg_index + 1`` аргументов, длинный хвост списка не мешает. Адресат через идентификатор
    требует ПОЛНОСТЬЮ разобранного списка аргументов без вызовов, способных переписать
    переменную-адресат (``_call_may_rewrite``; ``target_local`` — доказательство локальности
    имени, см. ``_literal_reaching_assignments``)."""
    args = _split_call_args(text_keep, pos, arg_index + 1)
    if not args or len(args) <= arg_index:
        return None
    arg = args[arg_index].strip()
    if _LITERAL_ARG_RE.fullmatch(arg):
        return _launch_arg_targets(arg, prior_keep_lines)
    if not _IDENT_RE.fullmatch(arg):
        return None
    # need больше возможного числа аргументов: возврат только по закрывающей ')'.
    all_args = _split_call_args(text_keep, pos, len(text_keep) + 1)
    if all_args is None:
        return None
    others = [a for i, a in enumerate(all_args) if i != arg_index]
    others_mask = "\n".join(mask_comments_and_strings("\n".join(others).splitlines()))
    name_cf = arg.casefold()
    if _call_may_rewrite(others_mask, name_cf, lambda: target_local is not None and bool(target_local(name_cf))):
        return None  # вычисление прочих аргументов может изменить переменную-адресат
    return _launch_arg_targets(arg, prior_keep_lines, target_local=target_local)


def _launch_receiver_allowed(
    receiver_heads: frozenset[str],
    receiver_context: tuple[frozenset[str], bool] | None,
) -> bool | None:
    """Общий предикат графа и аудита: ``True`` — есть доказанная незатенённая голова обёртки,
    ``False`` — все головы затенены, ``None`` — контекст или происхождение ребра не доказаны."""
    if not receiver_heads or receiver_context is None:
        return None
    shadow_names, complete = receiver_context
    if receiver_heads.issubset(shadow_names):
        return False
    return True if complete else None


def _extract_launch_edges(
    body_lines: list[str],
    body_start: int,
    *,
    receiver_context: tuple[frozenset[str], bool] | None = None,
    receiver_heads: dict[tuple[str, int, str | None, str], set[str]] | None = None,
    target_local: Callable[[str], bool] | None = None,
) -> list[tuple[str, int, str | None, str]]:
    """Рёбра запусков по имени в теле процедуры: ``(callee_name, line, via, kind)``.

    ``kind='background'`` — статический адресат (литерал либо достигающие литеральные
    присваивания); ``'background_dynamic'`` с пустым ``callee_name`` — вычисляемое имя, литерал
    неподдержанной формы либо недоказанный контекст получателя обёртки. ``line`` — строка
    запускающего вызова. Голова обёртки, затенённая именем контекста, исключается до разбора
    адресата; ``receiver_heads`` (выходной) — все головы обёрток, создавших ребро.
    ``target_local`` — доказательство локальности переменной-адресата
    (``_launch_target_locals``); ``None`` — не доказана."""
    full = mask_comments_and_strings(body_lines)
    keep = mask_comments_and_strings(body_lines, keep_string_content=True)
    text_full, text_keep = "\n".join(full), "\n".join(keep)
    out: list[tuple[str, int, str | None, str]] = []
    seen: set[tuple[str, int, str | None, str]] = set()
    for rx, arg_index in _BACKGROUND_LAUNCHERS:
        for m in rx.finditer(text_full):
            if _is_chain_member(text_full, m.start()):
                continue  # Объект. ФоновыеЗадания.Выполнить — метод члена цепочки
            receiver_cf = m.group("receiver").casefold()
            allowed = _launch_receiver_allowed(frozenset({receiver_cf}), receiver_context)
            if allowed is False:
                continue  # параметр/переменная/реквизит, а не поддерживаемая обёртка
            line = body_start + 1 + text_full.count("\n", 0, m.start())
            # Маски сохраняют смещения: включаем операторы текущей строки ДО вызова.
            # Неполный обязательный контекст получателя не доказывает статического ребра.
            prior_keep_lines = text_keep[: m.start()].split("\n")
            targets = (
                _launch_call_targets(text_keep, m.end(), arg_index, prior_keep_lines, target_local=target_local)
                if allowed
                else None
            )
            items: list[tuple[str, int, str | None, str]] = []
            for t in targets or []:
                edge = _launch_edge(t)
                if edge is not None:
                    items.append((edge[0], line, edge[1], "background"))
            # Имя не вычислено статически ЛИБО хоть один литерал нераспознанной формы: распознанные
            # рёбра остаются, нераспознанное помечается одной строкой с вычисляемым адресатом.
            if not targets or len(items) < len(targets):
                items.append(("", line, None, "background_dynamic"))
            for it in items:
                if receiver_heads is not None:
                    receiver_heads.setdefault(it, set()).add(receiver_cf)
                if it not in seen:
                    seen.add(it)
                    out.append(it)
    return out


# Затенение имени (§2.5.5): лексические имена области видимости процедуры и модуля. Один разбор
# на сборщик (получатель обёртки запуска) и аудит адресатов (голова прямого вызова). Между именем
# и «=» — любые пробельные символы: оператор продолжается через перевод строки, а комментарий в
# маске уже погашен пробелами (`ОМ` ↵ `= Новый Структура;` — присваивание).
_SCOPE_ASSIGN_RE = re.compile(
    r"(?:^|[;\n]|(?<![\w.])(?:Тогда|Then|Иначе|Else|Цикл|Do|Попытка|Try|Исключение|Except)(?!\w))[ \t]*"
    r"([^\W\d]\w*)\s*=",
    re.IGNORECASE,
)
_SCOPE_LOOP_RE = re.compile(r"(?<![\w.])(?:Для|For)\s+(?:(?:Каждого|Each)\s+)?([^\W\d]\w*)(?!\w)", re.IGNORECASE)
# Объявление читается до ';' через переводы строк: `Перем А,` ↵ `Б;` объявляет и Б.
_VAR_DECL_RE = re.compile(r"(?:^|[;\n])[ \t]*(?:Перем|Var)\s+([^;]*)", re.IGNORECASE)
# Предопределённые элементы (контекст модуля менеджера): категории, где они бывают.
_LAUNCH_PREDEFINED_CATEGORIES: frozenset[str] = frozenset(
    ["Catalogs", "ChartsOfCharacteristicTypes", "ChartsOfAccounts", "ChartsOfCalculationTypes"]
)


def _var_decl_names(decl: str) -> set[str]:
    """casefold-имена из хвоста ``Перем А Экспорт, Б``."""
    out: set[str] = set()
    for part in decl.split(","):
        words = part.split()
        if words:
            out.add(words[0].casefold())
    return out


def _module_var_names(masked_lines: list[str], procedures: list[dict]) -> frozenset[str]:
    """``Перем`` модуля ВНЕ процедур (casefold). ``masked_lines`` — маска ВСЕГО модуля.

    Промежуток между процедурами разбирается целиком, а не построчно: объявление может
    продолжаться на следующих строках до ``;``."""
    n = len(masked_lines)
    spans = sorted((max(0, p["line"] - 1), min(n, p.get("end_line") or n)) for p in procedures)
    names: set[str] = set()
    pos = 0  # первая строка, не покрытая ни одной из уже пройденных процедур
    for start, end in [*spans, (n, n)]:
        if start > pos:
            for m in _VAR_DECL_RE.finditer("\n" + "\n".join(masked_lines[pos:start])):
                names |= _var_decl_names(m.group(1))
        pos = max(pos, end)
    return frozenset(names)


def _launch_module_var_names(masked_lines: list[str], procedures: list[dict]) -> frozenset[str]:
    """``Перем`` модуля вне процедур — только имена получателей обёрток."""
    return _module_var_names(masked_lines, procedures) & _BACKGROUND_LAUNCHER_RECEIVERS_CF


def _procedure_scope_names(masked_lines: list[str], procedure: dict) -> set[str]:
    """Лексические имена процедуры (casefold): параметры (общий ``_split_params``), левые части
    присваиваний (в том числе после ``;`` и ключевых слов блока), переменные циклов, ``Перем``."""
    n = len(masked_lines)
    names: set[str] = {p.casefold() for p in _split_params(procedure.get("params") or "")}
    start = procedure["line"]
    end = procedure.get("end_line") or n
    body = "\n".join(masked_lines[start : max(start, min(end - 1, n))])
    for m in _SCOPE_ASSIGN_RE.finditer(body):
        names.add(m.group(1).casefold())
    for m in _SCOPE_LOOP_RE.finditer(body):
        names.add(m.group(1).casefold())
    for m in _VAR_DECL_RE.finditer(body):
        names |= _var_decl_names(m.group(1))
    return names


def _launch_receiver_context(
    module_lines: list[str],
    procedure: dict,
    module_context_names: frozenset[str] | None,
    *,
    module_var_names: frozenset[str] | None = None,
    masked_lines: list[str] | None = None,
) -> tuple[frozenset[str], bool]:
    """Имена, затеняющие получателя обёртки в процедуре, и полнота контекста.

    Лексические имена процедуры (``_procedure_scope_names``) и ``Перем`` модуля вне процедур плюс
    имена контекста модуля (реквизиты формы/объекта, предопределённые) — ``module_context_names``;
    ``None`` у него — описатель не прочитан: известные лексические имена сохраняются (доказанное
    затенение всё равно исключит запуск), но контекст объявляется неполным. Хранится только
    пересечение с именами получателей обёрток."""
    if masked_lines is None:
        masked_lines = mask_comments_and_strings(module_lines)
    names = _procedure_scope_names(masked_lines, procedure)
    if module_var_names is None:
        module_var_names = _launch_module_var_names(masked_lines, _parse_procedures_from_lines(module_lines))
    names |= module_var_names
    if module_context_names is not None:
        names |= module_context_names
    return frozenset(names & _BACKGROUND_LAUNCHER_RECEIVERS_CF), module_context_names is not None


def _descriptor_context_names(
    path: Path,
    kind: str,
    receivers_only: bool,
    only_names: frozenset[str] | None = None,
) -> frozenset[str] | None:
    """Имена контекста в описателе (``kind``: form | object | predefined), casefold.

    ``None`` — описатель не прочитан или не разобран: затенение недоказуемо. Валидность XML
    проверяется всегда. ``receivers_only`` — только имена получателей обёрток; тогда полный разбор
    идёт, лишь если такое имя в тексте вообще встречается (надмножественный префильтр: имя
    реквизита буквально содержит эту подстроку). ``only_names`` (casefold) — тот же префильтр для
    произвольных имен: ответ — пересечение с ними."""
    import xml.etree.ElementTree as ET

    from rlm_tools_bsl.bsl_xml_parsers import parse_form_xml, parse_metadata_xml, parse_predefined_items

    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        ET.fromstring(text)
    except ET.ParseError:
        return None
    if receivers_only and not _has_launch_marker(text):
        return frozenset()
    if only_names is not None:
        low = text.casefold()
        if not any(n in low for n in only_names):
            return frozenset()
    names: set[str] = set()
    if kind == "form":
        parsed = parse_form_xml(text)
        if parsed is None:
            return None
        names = {str(a.get("name") or "").split(".")[0].casefold() for a in parsed.get("attributes", [])}
    elif kind == "object":
        parsed = parse_metadata_xml(text)
        if parsed is None:
            return None
        for key in ("attributes", "tabular_sections", "dimensions", "resources"):
            names |= {str(a.get("name") or "").casefold() for a in parsed.get(key) or []}
    else:
        items = parse_predefined_items(text) or []
        names = {str(it.get("name") or "").casefold() for it in items}
    names.discard("")
    if receivers_only:
        names &= _BACKGROUND_LAUNCHER_RECEIVERS_CF
    if only_names is not None:
        names &= only_names
    return frozenset(names)


def _module_context_names(
    file_path: Path | str,
    base_path: str,
    info: BslFileInfo,
    *,
    borrowed_base_path: str | None = None,
    receivers_only: bool = False,
    only_names: frozenset[str] | None = None,
) -> frozenset[str] | None:
    """Имена контекста модуля, способные затенить голову вызова (§2.5.5), живым разбором описателя.

    Модуль формы — реквизиты формы; модуль объекта и набора записей — реквизиты, табличные части,
    измерения и ресурсы объекта; модуль менеджера — предопределённые элементы. Модуль без такого
    контекста (общий, команды, менеджера без предопределённых) — доказанно пустой ``frozenset()``;
    отказ обязательного чтения или разбора — ``None``. Не зависит от metadata-таблиц индекса:
    ``--no-metadata`` эту проверку не отключает.

    ``borrowed_base_path`` — корень ОСНОВНОЙ конфигурации для заимствованного модуля расширения:
    возвращаются только наследуемые имена (описатель расширения повторно не читается) и ``Перем``
    одноимённого модуля основной конфигурации. Доказанное отсутствие базового объекта/модуля —
    пустой набор; неоднозначность или отказ обязательного чтения — ``None``.

    ``only_names`` (casefold) — ответ только о названных именах, с тем же надмножественным
    префильтром по тексту описателя, что у ``receivers_only``: так ``_launch_target_locals``
    проверяет, не реквизит ли переменная-адресат запуска."""
    root = Path(borrowed_base_path) if borrowed_base_path else Path(base_path)
    cat, obj = info.category, info.object_name
    is_form = bool(info.form_name) or cat == "CommonForms"
    if (
        is_form
        or info.module_type in ("ObjectModule", "RecordSetModule")
        or (info.module_type == "ManagerModule" and cat in _LAUNCH_PREDEFINED_CATEGORIES)
    ):
        if not cat or not obj:
            return None
    names: set[str] = set()
    if is_form:
        form_dir = root / "CommonForms" / obj if cat == "CommonForms" else root / cat / obj / "Forms" / info.form_name
        path = next((c for c in (form_dir / "Form.form", form_dir / "Ext" / "Form.xml") if c.is_file()), None)
        if path is None:
            if borrowed_base_path and not form_dir.exists():
                return frozenset()  # формы нет в основной конфигурации — наследовать нечего
            return None
        got = _descriptor_context_names(path, "form", receivers_only, only_names)
    elif info.module_type in ("ObjectModule", "RecordSetModule"):
        obj_dir = root / cat / obj
        path = _find_metadata_xml(obj_dir, cat)
        if path is None:
            if borrowed_base_path and not obj_dir.exists() and not (root / cat / f"{obj}.xml").exists():
                return frozenset()
            return None
        got = _descriptor_context_names(path, "object", receivers_only, only_names)
    elif info.module_type == "ManagerModule" and cat in _LAUNCH_PREDEFINED_CATEGORIES:
        obj_dir = root / cat / obj
        predefined = obj_dir / "Ext" / "Predefined.xml"
        if predefined.is_file():
            got = _descriptor_context_names(predefined, "predefined", receivers_only, only_names)
        else:
            mdo = obj_dir / f"{obj}.mdo"
            if mdo.is_file():
                got = _descriptor_context_names(mdo, "predefined", receivers_only, only_names)
            elif _find_metadata_xml(obj_dir, cat) is not None:
                got = frozenset()  # CF-объект без Predefined.xml: предопределённых нет
            elif borrowed_base_path and not obj_dir.exists() and not (root / cat / f"{obj}.xml").exists():
                return frozenset()
            else:
                return None
    else:
        got = frozenset()
    if got is None:
        return None
    names |= got
    if borrowed_base_path:
        module_vars = _borrowed_module_var_names(root, info, receivers_only)
        if module_vars is None:
            return None
        names |= module_vars if only_names is None else module_vars & only_names
    return frozenset(names)


def _launch_module_context_names(
    file_path: Path | str,
    base_path: str,
    info: BslFileInfo,
    *,
    borrowed_base_path: str | None = None,
) -> frozenset[str] | None:
    """``_module_context_names`` только с именами получателей обёрток (контекст запуска по имени)."""
    return _module_context_names(file_path, base_path, info, borrowed_base_path=borrowed_base_path, receivers_only=True)


def _launch_target_locals(
    methods: list[dict],
    file_path: Path | str,
    base_path: str,
    info: BslFileInfo,
    masked: list[str],
) -> Callable[[dict], Callable[[str], bool]]:
    """Доказательство «переменная-адресат запуска — локальная переменная процедуры».

    Возвращает фабрику ``procedure -> (casefold-имя -> bool)`` для ``target_local`` разбора
    запуска. Имя доказанно локально, если оно не параметр процедуры, не ``Перем`` модуля и не
    имя контекста модуля (реквизит формы или объекта, табличная часть, измерение, ресурс,
    предопределенный элемент) при прочитанном описателе; непрочитанный описатель — не доказано.
    Такую переменную промежуточный вызов переписать не может, если не получил ее аргументом
    (``_call_may_rewrite``). Только для модулей основной конфигурации: у заимствованного модуля
    расширения контекст наследуется от основной конфигурации, и живой слой расширений этой
    фабрикой не пользуется. Все чтения ленивые и однократные на модуль: ``Перем`` модуля и
    описатель — при первом вопросе."""
    module_vars: frozenset[str] | None = None
    context_local: dict[str, bool] = {}

    def for_method(method: dict) -> Callable[[str], bool]:
        params: frozenset[str] | None = None

        def is_local(name_cf: str) -> bool:
            nonlocal module_vars, params
            if params is None:
                params = frozenset(p.casefold() for p in _split_params(method.get("params") or ""))
            if name_cf in params:
                return False
            if module_vars is None:
                module_vars = _module_var_names(masked, methods)
            if name_cf in module_vars:
                return False
            known = context_local.get(name_cf)
            if known is None:
                ctx = _module_context_names(file_path, base_path, info, only_names=frozenset({name_cf}))
                known = context_local[name_cf] = ctx is not None and name_cf not in ctx
            return known

        return is_local

    return for_method


def _borrowed_module_var_names(root: Path, info: BslFileInfo, receivers_only: bool) -> frozenset[str] | None:
    """``Перем`` модуля основной конфигурации с тем же тождеством.

    Одноимённый модуль ищется в обеих раскладках (CF ``…/Ext/…`` и EDT); нет ни одного —
    доказанное отсутствие (пустой набор), найдены оба либо отказ чтения — ``None``."""
    cat, obj, mtype = info.category, info.object_name, info.module_type
    if not cat or not obj or not mtype:
        return frozenset()
    if info.form_name:
        base_dir = root / cat / obj / "Forms" / info.form_name
        candidates = [base_dir / "Ext" / "Form" / "Module.bsl", base_dir / "Module.bsl"]
    elif cat == "CommonForms":
        base_dir = root / cat / obj
        candidates = [base_dir / "Ext" / "Form" / "Module.bsl", base_dir / "Module.bsl"]
    else:
        base_dir = root / cat / obj
        candidates = [base_dir / "Ext" / f"{mtype}.bsl", base_dir / f"{mtype}.bsl"]
    found = [c for c in candidates if c.is_file()]
    if not found:
        return frozenset()
    if len(found) > 1:
        return None
    try:
        text = found[0].read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    if receivers_only and not _has_launch_marker(text):
        return frozenset()
    lines = text.splitlines()
    names = _module_var_names(mask_comments_and_strings(lines), _parse_procedures_from_lines(lines))
    return names & _BACKGROUND_LAUNCHER_RECEIVERS_CF if receivers_only else names


def _module_launch_contexts(
    lines: list[str],
    methods: list[dict],
    file_path: Path | str,
    base_path: str,
    info: BslFileInfo,
    *,
    masked: list[str] | None = None,
) -> list[tuple[bool, tuple[frozenset[str], bool] | None]]:
    """По каждой процедуре: есть ли в её теле совпадение обёртки вне строк и комментариев, и
    контекст получателя (только для таких процедур).

    Контекст модуля (описатель) читается не более одного раза и только при реальном совпадении;
    модульные ``Перем`` собираются один раз. Общий путь сборки, обеих веток ``update`` и живого
    прохода по расширениям. ``masked`` — готовая ``mask_comments_and_strings(lines)``."""
    plan: list[tuple[bool, tuple[frozenset[str], bool] | None]] = [(False, None)] * len(methods)
    if masked is None:
        masked = mask_comments_and_strings(lines)
    whole = "\n".join(masked)
    low = whole.casefold()
    hits = sorted(pos for marker in _LAUNCH_MARKERS_CF for pos in _find_all(low, marker))
    if not hits:
        return plan  # имя обертки только в комментариях и строках
    # Строки с именем обертки, по возрастанию. casefold, не изменивший длину, сохраняет смещения
    # посимвольно; иначе (лигатуры, «ß») — проверка по телу каждой процедуры.
    hit_lines: list[int] | None = None
    if len(low) == len(whole):
        hit_lines, line, prev = [], 0, 0
        for pos in hits:
            line += whole.count("\n", prev, pos)
            prev = pos
            if not hit_lines or hit_lines[-1] != line:
                hit_lines.append(line)
    module_ctx: object = _UNSET
    module_vars: frozenset[str] | None = None
    n = len(lines)
    for i, method in enumerate(methods):
        start = method["line"]
        end = method["end_line"] if method["end_line"] else n
        body_end = min(end - 1, n)
        if start >= body_end:
            continue
        if hit_lines is not None:
            k = bisect.bisect_left(hit_lines, start)
            if k == len(hit_lines) or hit_lines[k] >= body_end:
                continue
        body = "\n".join(masked[start:body_end])
        # Подстрочный префильтр дешев; точные регулярки — только у тел-кандидатов.
        if hit_lines is None and not _has_launch_marker(body):
            continue
        if not any(rx.search(body) for rx, _ in _BACKGROUND_LAUNCHERS):
            continue
        if module_ctx is _UNSET:
            module_ctx = _launch_module_context_names(file_path, base_path, info)
        if module_vars is None:
            module_vars = _launch_module_var_names(masked, methods)
        ctx = _launch_receiver_context(
            lines,
            method,
            module_ctx,  # type: ignore[arg-type]
            module_var_names=module_vars,
            masked_lines=masked,
        )
        plan[i] = (True, ctx)
    return plan


_LAUNCH_DESCRIPTOR_SUFFIXES = (".xml", ".mdo", ".form")


def _launch_descriptor_owners(changed_rel_paths) -> tuple[set[str], set[tuple[str, str]]]:
    """Владельцы изменённых описателей для пересчёта фоновых рёбер (git fast path).

    Возвращает ``(префиксы каталогов форм, пары (категория, объект))``. Путь описателя сводится к
    владельцу по раскладке: ``<Кат>/<Объект>/Forms/<Ф>/…`` и ``CommonForms/<Ф>/…`` — форма,
    ``<Кат>/<Объект>.xml`` и прочие файлы под ``<Кат>/<Объект>/`` — объект (его модули объекта,
    набора записей и менеджера). Надмножество допустимо: лишний модуль лишь перечитывается."""
    from rlm_tools_bsl.format_detector import METADATA_CATEGORIES

    form_dirs: set[str] = set()
    objects: set[tuple[str, str]] = set()
    for p in changed_rel_paths:
        if not p.lower().endswith(_LAUNCH_DESCRIPTOR_SUFFIXES):
            continue
        parts = p.replace("\\", "/").split("/")
        if len(parts) < 2:
            continue  # Configuration.xml и пр. — контекст модулей не задают
        cat = parts[0]
        if cat == "CommonForms":
            form_dirs.add(f"CommonForms/{parts[1].rsplit('.', 1)[0] if len(parts) == 2 else parts[1]}/")
            continue
        if cat not in METADATA_CATEGORIES:
            continue
        if len(parts) == 2:
            objects.add((cat, parts[1].rsplit(".", 1)[0]))
            continue
        if len(parts) >= 4 and parts[2] == "Forms":
            form_dirs.add(f"{cat}/{parts[1]}/Forms/{parts[3]}/")
            continue
        objects.add((cat, parts[1]))
    return form_dirs, objects


def _launch_context_dependent_modules(
    conn: sqlite3.Connection,
    owners: tuple[set[str], set[tuple[str, str]]] | None,
    skip: set[str],
    *,
    untracked_forms: bool = False,
) -> list[str]:
    """Модули, контекст получателя обёртки которых зависит от описателя.

    Форма (объекта или общая), модуль объекта и набора записей, модуль менеджера категории с
    предопределёнными — и только с маркером запуска в тексте (``modules.launch_marker``: без
    имени обертки описатель запуска не создаст; ``NULL`` и база без колонки — неизвестно,
    модуль берется). ``owners=None`` — все такие модули (дельта описателей не доказана);
    ``untracked_forms`` — плюс формы EDT (``Form.form`` в снимке ``file_paths`` нет, его
    изменение полный скан доказать не может); ``skip`` — модули, уже переобработанные
    BSL-дельтой этого же обновления."""
    out: list[str] = []
    form_dirs, objects = owners if owners is not None else (set(), set())
    try:
        rows = conn.execute(
            "SELECT rel_path, category, object_name, module_type, is_form, launch_marker FROM modules"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = [
            (*r, None)
            for r in conn.execute("SELECT rel_path, category, object_name, module_type, is_form FROM modules")
        ]
    for row in rows:
        rel, cat, obj, mtype, is_form, marker = row[0], row[1], row[2], row[3], row[4], row[5]
        if rel in skip or marker == 0:
            continue
        form_like = bool(is_form) or cat == "CommonForms"
        if not (
            form_like
            or mtype in ("ObjectModule", "RecordSetModule")
            or (mtype == "ManagerModule" and cat in _LAUNCH_PREDEFINED_CATEGORIES)
        ):
            continue
        if owners is None:
            out.append(rel)
        elif form_like:
            if any(rel.startswith(d) for d in form_dirs) or (untracked_forms and "/ext/form/" not in rel.casefold()):
                out.append(rel)
        elif (cat, obj) in objects:
            out.append(rel)
    return out


def _descriptor_delta_owners(
    conn: sqlite3.Connection, fresh_rows: list[tuple]
) -> tuple[set[str], set[tuple[str, str]]] | None:
    """Владельцы описателей, изменившихся с прошлого снимка ``file_paths`` (полный скан update).

    Снимок хранит размер и mtime каждого ``.xml``/``.mdo``; описатель, у которого они
    разошлись, появившийся или исчезнувший — изменен, и его владелец (форма, объект) находится
    тем же ``_launch_descriptor_owners``, что у git-ветки. ``fresh_rows`` — свежий
    ``_collect_file_paths``. ``None`` — снимка нет (дельта недоказуема)."""
    try:
        old = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT rel_path, size, mtime FROM file_paths")}
    except sqlite3.OperationalError:
        return None
    if not old:
        return None
    new = {r[0]: (r[5], r[6]) for r in fresh_rows}
    changed = [
        rel
        for rel in old.keys() | new.keys()
        if rel.lower().endswith(_LAUNCH_DESCRIPTOR_SUFFIXES) and old.get(rel) != new.get(rel)
    ]
    return _launch_descriptor_owners(changed)


def _refresh_launch_rows(conn: sqlite3.Connection, base_path: str, rel_paths: list[str]) -> int:
    """Пересчитать фоновые строки ``calls`` модулей по ТЕКУЩЕМУ контексту получателя обёртки.

    BSL этих модулей не менялся, поменяться мог только описатель (реквизит формы/объекта,
    предопределённый элемент), а он затеняет либо открывает голову обёртки. Пересчитываются
    только строки ``call_kind IN ('background','background_dynamic')`` существующих методов: id
    методов и прямые вызовы сохраняются, ключи новых строк — тем же резолвером, что у сборки.
    Возвращает число модулей, где фоновые строки изменились."""
    base = Path(base_path)
    common: dict | None = None
    managers: dict | None = None
    refreshed = 0
    for rel in rel_paths:
        row = conn.execute("SELECT id FROM modules WHERE rel_path = ?", (rel,)).fetchone()
        if row is None:
            continue
        mod_id = row[0]
        fp = base / rel
        try:
            with open(fp, encoding="utf-8-sig", errors="replace") as f:
                content = f.read()
        except OSError:
            continue
        if not _has_launch_marker(content):
            continue
        lines = content.splitlines()
        masked = mask_comments_and_strings(lines)
        methods = _parse_procedures_from_lines(lines, masked=masked)
        info = parse_bsl_path(str(fp), base_path)
        plan = _module_launch_contexts(lines, methods, fp, base_path, info, masked=masked)
        target_locals = _launch_target_locals(methods, fp, base_path, info, masked)
        id_by_line = {r[1]: r[0] for r in conn.execute("SELECT id, line FROM methods WHERE module_id = ?", (mod_id,))}
        new_rows: list[tuple[int, str, int, str | None, str]] = []
        n = len(lines)
        for method, (scan, ctx) in zip(methods, plan):
            if not scan:
                continue
            mid = id_by_line.get(method["line"])
            if mid is None:
                continue
            start = method["line"]
            body_end = min((method["end_line"] or n) - 1, n)
            for callee, ln, via, kind in _extract_launch_edges(
                _blank_signature_tail(lines[start:body_end], _signature_tail(method)),
                start,
                receiver_context=ctx,
                target_local=target_locals(method),
            ):
                new_rows.append((mid, callee, ln, via, kind))
        method_ids = list(id_by_line.values())
        if not method_ids:
            continue
        old_rows: list[tuple] = []
        for chunk in _chunked(method_ids):
            ph = ",".join("?" * len(chunk))
            old_rows.extend(
                tuple(r)
                for r in conn.execute(
                    f"SELECT caller_id, callee_name, line, callee_via, call_kind FROM calls "  # noqa: S608
                    f"WHERE caller_id IN ({ph}) AND call_kind IN ('background', 'background_dynamic')",
                    chunk,
                )
            )

        def _key(r: tuple) -> tuple:
            return tuple((v is not None, v) for v in r)

        if sorted(old_rows, key=_key) == sorted(new_rows, key=_key):
            continue
        for chunk in _chunked(method_ids):
            ph = ",".join("?" * len(chunk))
            conn.execute(
                f"DELETE FROM calls WHERE caller_id IN ({ph}) "  # noqa: S608
                "AND call_kind IN ('background', 'background_dynamic')",
                chunk,
            )
        if new_rows:
            if common is None:
                common = _build_common_exported(conn)
                managers = _build_manager_modules(conn)
            out_rows = []
            for mid, callee, ln, via, kind in new_rows:
                if kind == "background_dynamic" or not callee:
                    key = None
                elif via:
                    key = _manager_callee_key(managers, via, callee)  # type: ignore[arg-type]
                else:
                    a, _, b = callee.partition(".")
                    target = common.get((a.casefold(), b.casefold()))
                    key = _make_callee_key(target, b) if target else None
                out_rows.append((mid, callee, ln, key, via, kind))
            conn.executemany(
                "INSERT INTO calls (caller_id, callee_name, line, callee_key, callee_via, call_kind) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                out_rows,
            )
        refreshed += 1
    return refreshed


def _prev_code_char(masked: list[str], idx: int, pos: int) -> tuple[int, int] | None:
    """Значащий символ перед ``(idx, pos)`` маски тела — ``(строка, позиция)``: пробельные символы, перевод строки,
    пустые строки и погашенные маской комментарии пропускаются (как в `_is_chain_member_in_lines`); дошли до начала
    тела — ``None``."""
    code = masked[idx]
    j = pos - 1
    while True:
        while j >= 0 and code[j].isspace():
            j -= 1
        if j >= 0:
            return idx, j
        idx -= 1
        if idx < 0:
            return None
        code = masked[idx]
        j = len(code) - 1


def _ident_ending_at(code: str, j: int) -> int | None:
    """Начало идентификатора, последний символ которого — ``code[j]``; ``code[j]`` не символ слова — ``None``."""
    ch = code[j]
    if not (ch.isalnum() or ch == "_"):
        return None
    k = j
    while k > 0 and (code[k - 1].isalnum() or code[k - 1] == "_"):
        k -= 1
    return k


def _head_before_dot(masked: list[str], idx: int, pos: int) -> tuple[str, int, int] | None:
    """Голова квалифицированного вызова (v1.47.0) для имени на ``(idx, pos)`` маски тела.

    Перед именем точка — через пробельные символы и перевод строки (``Модуль.`` ⏎ ``Метод(``, ``Модуль. Метод(``,
    ``Модуль .Метод(``, ``Модуль`` ⏎ ``.Метод(``), — ``(голова, строка головы, позиция головы)``: идентификатор перед
    точкой (тоже через пробелы и перевод строки). Точки нет либо перед ней не идентификатор (``Получить().Член(``,
    ``Элементы[Имя].Член(``) — ``None``."""
    loc = _prev_code_char(masked, idx, pos)
    if loc is None or masked[loc[0]][loc[1]] != ".":
        return None
    loc = _prev_code_char(masked, loc[0], loc[1])
    if loc is None:
        return None
    i, j = loc
    k = _ident_ending_at(masked[i], j)
    if k is None:
        return None
    return masked[i][k : j + 1], i, k


def _name_before_paren(masked: list[str], idx: int) -> tuple[str, int, int] | None:
    """Имя вызова с переносом перед скобкой (v1.47.0): строка ``idx`` маски тела начинается с ``(`` (после пробельных
    символов) — ``(имя, строка имени, позиция имени)``: идентификатор в конце предыдущей значащей строки В ПРЕДЕЛАХ
    ТЕЛА (пустые строки и погашенные комментарии пропускаются). Нет идентификатора в конце — ``None``."""
    code = masked[idx]
    p = len(code) - len(code.lstrip())
    if p >= len(code) or code[p] != "(":
        return None
    loc = _prev_code_char(masked, idx, p)
    if loc is None:
        return None
    i, j = loc
    k = _ident_ending_at(masked[i], j)
    if k is None:
        return None
    return masked[i][k : j + 1], i, k


def _qualified_edge_meta(masked: list[str], h_idx: int, h_pos: int) -> tuple[str | None, str | None]:
    """``(via, kind)`` квалифицированного ребра по голове на ``(h_idx, h_pos)`` — правила той же строки: ``via`` —
    категория коллекции, если голова — второе звено ``Коллекция.X.`` (коллекция без точки слева); ``kind='member'``,
    если перед головой точка и это не коллекция (получатель — значение, а не модуль)."""
    pre = _head_before_dot(masked, h_idx, h_pos)
    if pre is not None:
        coll, c_idx, c_pos = pre
        category = _CALL_MANAGER_COLLECTIONS.get(coll.casefold())
        if category is not None and not _is_chain_member_in_lines(masked, c_idx, c_pos):
            return category, None
    if _is_chain_member_in_lines(masked, h_idx, h_pos):
        return None, "member"
    return None, None


# v1.47.0 (П12): строка, код которой начинается с «(», — продолжение вызова с переносом перед скобкой.
_LEADING_PAREN_RE = re.compile(r"\s*\(")


def _extract_calls_from_body(
    lines: list[str],
    start_line: int,
    end_line: int,
    scan_launches: bool = False,
    *,
    launch_receiver_context: tuple[frozenset[str], bool] | None = None,
    launch_receiver_heads: dict[tuple[str, int, str | None, str], set[str]] | None = None,
    launch_target_local: Callable[[str], bool] | None = None,
    signature_tail: int = 0,
    module_mask: tuple[list[str], list[bool]] | None = None,
) -> list[tuple[str, int, str | None, str | None]]:
    """Extract call targets from method body lines.

    Args:
        lines: All lines of the file (0-indexed).
        start_line: 1-based start (definition line, skipped).
        end_line: 1-based end (EndProcedure line, skipped).

    Returns:
        List of ``(callee_name, line_number_1based, via, kind)``. ``callee_name`` has at
        most ONE dot (``A.B`` или голое ``B``). v17: ``via`` — категория коллекции у
        ``Коллекция.X.Метод(`` (тогда ``callee_name`` = ``X.Метод``), ``kind='member'`` —
        метод члена цепочки ``Выражение.Член.Метод(`` (получатель — значение, а не модуль).

    ``scan_launches`` (файл содержит маркер запуска) — после построчного прохода добавляются
    рёбра запусков по имени (``_extract_launch_edges``) с ``line`` запускающего вызова.
    ``launch_receiver_context`` — имена, затеняющие получателя обёртки, и полнота контекста;
    ``None`` при включённом разборе — контекст НЕ доказан (только ``background_dynamic``).
    ``launch_receiver_heads`` — выходной словарь «ребро запуска → головы обёрток».
    ``launch_target_local`` — доказательство локальности переменной-адресата запуска
    (``_launch_target_locals``); ``None`` — не доказана, любой непрозрачный вызов гасит адресат.
    ``signature_tail`` — число строк хвоста многострочной сигнатуры после строки объявления
    (``_signature_tail``): для разбора запусков они гасятся, иначе склеились бы с первым
    оператором тела.
    ``module_mask`` — ``(маска модуля, line_states)`` от ``mask_comments_and_strings`` по ВСЕМ
    строкам файла: если тело начинается вне литерала, его маска — готовый срез (тот же результат,
    что пересчет по срезу строк); иначе — пересчет, как без нее.
    """
    calls: list[tuple[str, int, str | None, str | None]] = []

    # Body line range (0-based indices): skip the definition line and the
    # EndProcedure/EndFunction line.
    body_start = start_line  # 0-based index of the first body line (def skipped)
    body_end = min(end_line - 1, len(lines))  # skip EndProcedure line
    if body_start >= body_end:
        return calls

    # Маска тела ТОЙ ЖЕ ДЛИНЫ: комментарии и содержимое строковых литералов (в том числе
    # многострочных текстов запросов с продолжением ``|``) погашены пробелами. Поэтому
    # функции языка запросов внутри литерала (ЕСТЬNULL(/ВЫРАЗИТЬ(/СУММА() ложными рёбрами
    # не становятся, а смещения совпадений применимы к соседним строкам: проверка «перед
    # головой стоит точка цепочки» идёт назад через перевод строки и погашенный комментарий
    # (``Объект.`` ↵ ``ОМ.Метод()``), чего построчно вырезанный код дать не мог.
    #
    # Line numbering: ``idx`` is 0-based in the slice ``lines[body_start:body_end]``;
    # the absolute 1-based line number of the original file is ``body_start + idx + 1``.
    if module_mask is not None and not module_mask[1][body_start]:
        full = module_mask[0][body_start:body_end]
    else:
        full = mask_comments_and_strings(lines[body_start:body_end])
    # Дедуп по строке ИМЕНИ (v1.47.0: ребро переноса перед скобкой пишется строкой имени и дедупится с её рёбрами).
    seen_q_at: dict[int, set[tuple[str, str | None, str | None]]] = {}
    seen_bare_at: dict[int, set[str]] = {}
    for idx, code in enumerate(full):
        # Все три регулярки вызова требуют «(» в той же строке: строка без нее ребер не дает.
        if "(" not in code:
            continue

        line_number = body_start + idx + 1  # 1-based absolute

        # Дедуп на строке — по (callee_name, via, kind) у квалифицированных и по имени у
        # голых: прямой вызов и член цепочки одного имени — РАЗНЫЕ рёбра. Квалифицированные
        # имена содержат точку, поэтому с голыми не пересекаются.
        seen_q = seen_q_at.setdefault(idx, set())
        seen_bare = seen_bare_at.setdefault(idx, set())

        # v1.47.0 (П12): «Имя» ⏎ «(» — ребро имени в конце предыдущей значащей строки, как в одну строку:
        # ключевое слово — ребра нет, точка перед именем — квалифицированное, иначе голое (с фильтром платформы).
        if _LEADING_PAREN_RE.match(code):
            before = _name_before_paren(full, idx)
            if before is not None and before[0].lower() not in _BSL_KEYWORDS_LOWER:
                name, n_idx, n_pos = before
                n_line = body_start + n_idx + 1
                head = _head_before_dot(full, n_idx, n_pos)
                if head is not None:
                    if head[0].lower() not in _BSL_KEYWORDS_LOWER:
                        via, kind = _qualified_edge_meta(full, head[1], head[2])
                        item = (f"{head[0]}.{name}", via, kind)
                        n_seen = seen_q_at.setdefault(n_idx, set())
                        if item not in n_seen:
                            n_seen.add(item)
                            calls.append((item[0], n_line, via, kind))
                elif (
                    not _is_chain_member_in_lines(full, n_idx, n_pos) and name.casefold() not in _BSL_GLOBAL_FUNCS_LOWER
                ):
                    n_bare = seen_bare_at.setdefault(n_idx, set())
                    if name not in n_bare:
                        n_bare.add(name)
                        calls.append((name, n_line, None, None))

        # Коллекция.X.Метод( — позиция X → категория. Дешёвый префильтр: у такого
        # вызова в строке не меньше двух точек.
        mgr_at: dict[int, str] = {}
        if code.count(".") >= 2:
            for mm in _MANAGER_CALL_RE.finditer(code):
                if _is_chain_member_in_lines(full, idx, mm.start(1)):
                    continue  # Метаданные. Справочники.X.Метод — член цепочки, не менеджер
                mgr_at[mm.start(2)] = _CALL_MANAGER_COLLECTIONS[mm.group(1).casefold()]

        # Qualified calls first: Module.Method(
        if "." in code:
            for qm in _QUALIFIED_CALL_RE.finditer(code):
                module_part = qm.group(1)
                method_part = qm.group(2)
                if module_part.lower() in _BSL_KEYWORDS_LOWER:
                    continue
                if method_part.lower() in _BSL_KEYWORDS_LOWER:
                    continue
                callee = f"{module_part}.{method_part}"
                via = mgr_at.get(qm.start())
                kind = "member" if via is None and _is_chain_member_in_lines(full, idx, qm.start()) else None
                item = (callee, via, kind)
                if item not in seen_q:
                    seen_q.add(item)
                    calls.append((callee, line_number, via, kind))

        # Simple calls: FunctionName(
        for sm in _SIMPLE_CALL_RE.finditer(code):
            func_name = sm.group(1)
            if func_name.lower() in _BSL_KEYWORDS_LOWER:
                continue
            # v1.47.0 (Д12): точка перед именем через пробел или перевод строки (`Модуль.` ⏎ `Метод(`,
            # `Модуль. Метод(`, `Модуль .Метод(`, `Модуль` ⏎ `.Метод(`) — квалифицированное ребро со строкой ИМЕНИ, голого
            # нет; перед точкой не идентификатор (`…().` ⏎ `Метод(`, `…[…].` ⏎ `Метод(`) — ребра нет.
            # Голова ищется, только когда перед именем точка, пробельный символ или начало строки.
            start_pos = sm.start()
            prev_ch = code[start_pos - 1] if start_pos > 0 else ""
            if prev_ch == ".":
                if start_pos > 1 and (code[start_pos - 2].isalnum() or code[start_pos - 2] == "_"):
                    continue  # `Голова.Имя(` вплотную — ребро квалифицированной ветки выше
                need_head = True
            elif not prev_ch or prev_ch.isspace():
                left = code[:start_pos].rstrip()
                need_head = not left or left[-1] == "."
            else:
                need_head = False
            if need_head:
                head = _head_before_dot(full, idx, start_pos)
                if head is not None:
                    if head[0].lower() not in _BSL_KEYWORDS_LOWER:
                        via, kind = _qualified_edge_meta(full, head[1], head[2])
                        item = (f"{head[0]}.{func_name}", via, kind)
                        if item not in seen_q:
                            seen_q.add(item)
                            calls.append((item[0], line_number, via, kind))
                    continue
                if _is_chain_member_in_lines(full, idx, start_pos):
                    continue  # метод выражения (`Получить().` ⏎ `Член(`) — получатель не модуль, голого ребра нет
            # Drop bare calls to reserved platform globals (Сообщить/НСтр/Новый
            # Структура(/…): permanently unresolved navigation noise. Applied
            # ONLY here, never to the qualified Module.Method branch above.
            if func_name.casefold() in _BSL_GLOBAL_FUNCS_LOWER:
                continue
            if func_name not in seen_bare:
                seen_bare.add(func_name)
                calls.append((func_name, line_number, None, None))

    if scan_launches:
        calls.extend(
            _extract_launch_edges(
                _blank_signature_tail(lines[body_start:body_end], signature_tail),
                body_start,
                receiver_context=launch_receiver_context,
                receiver_heads=launch_receiver_heads,
                target_local=launch_target_local,
            )
        )
    return calls


# ---------------------------------------------------------------------------
# Configuration XML parsing (Level 1 metadata)
# ---------------------------------------------------------------------------
def _parse_configuration_meta(base_path: str) -> dict[str, str]:
    """Extract top-level config metadata from Configuration.xml (CF) or Configuration.mdo (EDT).

    Returns dict with keys: config_name, config_synonym, config_version,
    config_vendor, source_format, config_role.
    """
    import xml.etree.ElementTree as ET

    from rlm_tools_bsl.format_detector import SourceFormat, _detect_format_listing

    base = Path(base_path)
    # v1.48.0: тот же FormatInfo, что detect_format, вдвое дешевле — Level-1 считается на каждом update.
    fmt_info = _detect_format_listing(base_path)
    # detect_format returns FormatInfo; extract the primary_format enum value
    if hasattr(fmt_info, "primary_format"):
        fmt_str = fmt_info.primary_format.value
    elif isinstance(fmt_info, SourceFormat):
        fmt_str = fmt_info.value
    else:
        fmt_str = str(fmt_info)
    meta: dict[str, str] = {"source_format": fmt_str}

    # Store shallow bsl_file_count from detect_format (fast glob, not rglob)
    if hasattr(fmt_info, "bsl_file_count"):
        meta["shallow_bsl_count"] = str(fmt_info.bsl_file_count)

    # Store has_configuration_xml flag
    meta["has_configuration_xml"] = "1" if (base / "Configuration.xml").is_file() else "0"

    # Try CF format: Configuration.xml in root
    cf_xml = base / "Configuration.xml"
    mdo_xml = base / "Configuration" / "Configuration.mdo"

    ns_cf = {
        "md": "http://v8.1c.ru/8.3/MDClasses",
        "v8": "http://v8.1c.ru/8.1/data/core",
    }

    def _cf_text(props, tag: str) -> str:
        el = props.find(f"md:{tag}", ns_cf)
        return (el.text or "").strip() if el is not None else ""

    def _cf_synonym(props) -> str:
        syn_el = props.find("md:Synonym", ns_cf)
        if syn_el is None:
            return ""
        for item in syn_el.findall("v8:item", ns_cf):
            lang = item.find("v8:lang", ns_cf)
            content = item.find("v8:content", ns_cf)
            if lang is not None and content is not None and lang.text == "ru":
                return (content.text or "").strip()
        # Fallback to first item
        for item in syn_el.findall("v8:item", ns_cf):
            content = item.find("v8:content", ns_cf)
            if content is not None and content.text:
                return content.text.strip()
        return ""

    if cf_xml.is_file():
        try:
            tree = ET.parse(str(cf_xml))
            root = tree.getroot()
            # Find <Configuration><Properties>
            cfg_el = root.find("md:Configuration", ns_cf)
            if cfg_el is not None:
                props = cfg_el.find("md:Properties", ns_cf)
                if props is not None:
                    meta["config_name"] = _cf_text(props, "Name")
                    meta["config_synonym"] = _cf_synonym(props)
                    meta["config_version"] = _cf_text(props, "Version")
                    meta["config_vendor"] = _cf_text(props, "Vendor")
                    ext_el = props.find("md:ConfigurationExtensionPurpose", ns_cf)
                    if ext_el is not None and ext_el.text:
                        meta["config_role"] = "extension"
                        meta["extension_purpose"] = ext_el.text.strip()
                    else:
                        meta["config_role"] = "base"
                    meta["extension_prefix"] = _cf_text(props, "NamePrefix")
        except (ET.ParseError, OSError):
            pass
    elif mdo_xml.is_file():
        try:
            tree = ET.parse(str(mdo_xml))
            root = tree.getroot()

            def _mdo_text(tag: str) -> str:
                for ch in root:
                    local = ch.tag.split("}")[-1] if "}" in ch.tag else ch.tag
                    if local == tag and ch.text:
                        return ch.text.strip()
                return ""

            def _mdo_synonym() -> str:
                for ch in root:
                    local = ch.tag.split("}")[-1] if "}" in ch.tag else ch.tag
                    if local == "synonym":
                        # Look for <v8:item> children
                        for item in ch:
                            item_local = item.tag.split("}")[-1] if "}" in item.tag else item.tag
                            if item_local == "item":
                                lang_el = None
                                content_el = None
                                for sub in item:
                                    sl = sub.tag.split("}")[-1] if "}" in sub.tag else sub.tag
                                    if sl == "lang":
                                        lang_el = sub
                                    elif sl == "content":
                                        content_el = sub
                                if lang_el is not None and content_el is not None:
                                    if lang_el.text == "ru":
                                        return (content_el.text or "").strip()
                        # Fallback: text content directly
                        if ch.text and ch.text.strip():
                            return ch.text.strip()
                return ""

            meta["config_name"] = _mdo_text("name")
            meta["config_synonym"] = _mdo_synonym()
            meta["config_version"] = _mdo_text("version")
            meta["config_vendor"] = _mdo_text("vendor")
            ext = _mdo_text("configurationExtensionPurpose")
            if ext:
                meta["config_role"] = "extension"
                meta["extension_purpose"] = ext
            else:
                meta["config_role"] = "base"
            meta["extension_prefix"] = _mdo_text("namePrefix")
        except (ET.ParseError, OSError):
            pass

    return meta


# ---------------------------------------------------------------------------
# Level-2 metadata collection (ES, SJ, FO)
# ---------------------------------------------------------------------------
# Категории-владельцы макетов (CF-раскладка ``<Категория>/<Объект>/Templates/<Имя>.xml``).
# Перечислять их поимённо не нужно: описатель макета опознаётся ПО ПУТИ, а не по
# списку категорий, — иначе новая категория молча потеряла бы свои макеты.
_TEMPLATE_OWNER_DEPTH = 4  # Категория / Объект / Templates / Имя.xml


def _owner_ref_for(category: str, object_name: str) -> str:
    """Каноническая ссылка владельца: ``Documents`` + ``Заказ`` → ``Document.Заказ``.

    Через карту категорий, а НЕ через ``canonicalize_type_ref``: тот знает только
    ЕДИНСТВЕННЫЕ формы (``Document.X``) и на ``Documents.X`` возвращает пустую
    строку, то есть построение ссылки молча ушло бы в некононический фолбэк, а
    ``declared_register_records.document_ref`` уже хранит ``Document.X``.
    """
    return f"{_CATEGORY_TO_REF_HEAD.get(category, category)}.{object_name}"


# v1.51.0: пути прогрева разделов сборщика метаданных — РОВНО файлы, которые раздел читает у элемента своего цикла, в
# порядке чтения (зовутся в потоке прогрева `_WarmAhead`; несуществующий путь прогрев пропускает сам). Правило выбора
# там, где оно не по имени, — общая функция с разделом (`_common_command_files`, `_command_entry_files`,
# `_find_metadata_xml`).
_SECOND = operator.itemgetter(1)  # `(имя, описатель)` перечислителя `_iter_category_descriptors`


def _xdto_warm_paths(fp: Path) -> tuple[Path, ...]:
    """Пакет XDTO: описатель, у EDT (``.mdo``) — и ``Package.xdto`` рядом."""
    return (fp, fp.parent / "Package.xdto") if fp.suffix.lower() == ".mdo" else (fp,)


def _predefined_warm_paths(obj_dir: Path) -> tuple[Path, ...]:
    """Предопределённые объекта: CF ``Ext/Predefined.xml``, иначе ``.mdo`` EDT (как раздел)."""
    if not obj_dir.is_dir():
        return ()
    predef = obj_dir / "Ext" / "Predefined.xml"
    return (predef,) if predef.is_file() else (obj_dir / f"{obj_dir.name}.mdo",)


def _exchange_plan_warm_paths(plan_dir: Path) -> tuple[Path, ...]:
    """Состав плана обмена: CF ``Ext/Content.xml`` и ``.mdo`` EDT (раздел читает оба, какие есть)."""
    return (plan_dir / "Ext" / "Content.xml", plan_dir / f"{plan_dir.name}.mdo")


def _defined_type_warm_paths(fp: Path) -> tuple[Path, ...]:
    """Определяемый тип: CF ``<Имя>.xml``, EDT ``<Имя>/<Имя>.mdo`` (у файла ``.xml`` второй путь не существует)."""
    mdo = fp / f"{fp.name}.mdo"
    return (fp, mdo) if fp.suffix.lower() == ".xml" else (mdo,)


def _common_command_files(fp: Path) -> list[Path]:
    """Файл описания общей команды — элемента ``CommonCommands``: CF ``<Имя>.xml``, EDT ``<Имя>/<Имя>.mdo`` (иначе
    ``.command``)."""
    if fp.is_file() and fp.suffix.lower() == ".xml":
        return [fp]
    if fp.is_dir():
        # EDT: <Name>/<Name>.mdo (alternative .command path)
        for cand in (fp / f"{fp.name}.mdo", fp / f"{fp.name}.command"):
            if cand.is_file():
                return [cand]
    return []


def _common_template_warm_paths(entry: Path) -> tuple[Path, ...]:
    """Общий макет: CF ``<Имя>.xml``, EDT ``<Имя>/<Имя>.mdo`` (у файла ``.xml`` второй путь не существует)."""
    mdo = entry / f"{entry.name}.mdo"
    return (entry, mdo) if entry.suffix.lower() == ".xml" else (mdo,)


def _owner_mdo_warm_path(fp: Path) -> Path | None:
    """``.mdo`` владельца макетов EDT (``<Категория>/<Имя>/<Имя>.mdo``, кроме общих макетов)."""
    return fp if fp.parent.name == fp.stem and fp.parent.parent.name != "CommonTemplates" else None


def _collect_templates(base: Path, read: Callable[[Path], str], warm: _WarmSections | None = None) -> list[tuple]:
    """Макеты конфигурации: ``(owner_ref, name, synonym, template_type, file)``.

    ТРИ раскладки, а не две:

    * CF, макет объекта — отдельный описатель ``<Владелец>/Templates/<Имя>.xml``
      (на боевой конфигурации 15 190 файлов, разбор ~2.3 с);
    * CF/EDT, ОБЩИЙ макет — ``CommonTemplates/<Имя>.xml`` либо
      ``CommonTemplates/<Имя>/<Имя>.mdo`` с корнем ``mdclass:CommonTemplate``
      и БЕЗ вложенного блока ``<templates>``; ``owner_ref`` у таких строк пуст —
      владельца у общего макета нет;
    * EDT, макет объекта — повторяющийся блок ``<templates>`` внутри ``.mdo``
      владельца.

    Тип НЕ выводится из расширения файла полезной нагрузки (``Template.mxlx`` /
    ``Template.txt``), хотя догадка напрашивается: ``file_paths`` индексирует
    только ``.bsl`` и ``.mdo``, а наборы триггеров инкрементального обновления
    знают ``.xml``/``.mdo``/``.form``/``.rights`` — замена расширения полезной
    нагрузки не попала бы ни в один из них, и таблица протухла бы молча. Читая тип
    из описателя/``.mdo``, мы инвалидируемся тем же триггером, что и все остальные
    метаданные объекта.

    ``warm`` (v1.51.0) — прогрев разделов сборщика метаданных (``_WarmSections``): каждая из трёх раскладок греет свои
    файлы на окно вперёд; без него — без прогрева.
    """
    from rlm_tools_bsl.bsl_xml_parsers import parse_metadata_xml, parse_template_descriptor

    section = warm.section if warm is not None else _no_warm_section
    rows: list[tuple] = []

    # 1. CF-описатели макетов объектов: <Категория>/<Объект>/Templates/<Имя>.xml
    for fp in section(sorted(base.glob("*/*/Templates/*.xml"))):
        if not fp.is_file():
            continue
        parts = fp.relative_to(base).parts
        if len(parts) != _TEMPLATE_OWNER_DEPTH:
            continue
        content = read(fp)
        if not content:
            continue
        parsed = parse_template_descriptor(content)
        if not parsed:
            continue
        owner_ref = _owner_ref_for(parts[0], parts[1])
        rows.append(
            (
                owner_ref,
                parsed["name"],
                parsed.get("synonym") or "",
                parsed.get("template_type") or "",
                fp.relative_to(base).as_posix(),
            )
        )

    # 2. Общие макеты: CF-файл рядом либо EDT-каталог с .mdo
    common_dir = base / "CommonTemplates"
    if common_dir.is_dir():
        for entry in section(sorted(common_dir.iterdir()), _common_template_warm_paths):
            fp = None
            if entry.is_file() and entry.suffix.lower() == ".xml":
                fp = entry
            elif entry.is_dir():
                candidate = entry / f"{entry.name}.mdo"
                if candidate.is_file():
                    fp = candidate
            if fp is None:
                continue
            content = read(fp)
            if not content:
                continue
            parsed = parse_template_descriptor(content)
            if not parsed:
                continue
            rows.append(
                (
                    "",
                    parsed["name"],
                    parsed.get("synonym") or "",
                    parsed.get("template_type") or "",
                    fp.relative_to(base).as_posix(),
                )
            )

    # 3. EDT: блоки <templates> внутри .mdo владельца. Подстрочный префильтр по
    # СЫРОМУ тексту — надмножественный тест, ложных отрицаний дать не может:
    # блок, объявляющий макет, буквально содержит эту подстроку.
    for fp in section(sorted(base.glob("*/*/*.mdo")), _owner_mdo_warm_path):
        if not fp.is_file() or fp.parent.name != fp.stem:
            continue
        parts = fp.relative_to(base).parts
        if parts[0] == "CommonTemplates":
            continue
        content = read(fp)
        if not content or "<templates" not in content:
            continue
        try:
            parsed = parse_metadata_xml(content)
        except Exception:
            continue
        if not parsed:
            continue
        owner_ref = _owner_ref_for(parts[0], parts[1])
        rel = fp.relative_to(base).as_posix()
        for tmpl in parsed.get("templates") or []:
            if not isinstance(tmpl, dict) or not tmpl.get("name"):
                continue
            rows.append(
                (
                    owner_ref,
                    tmpl["name"],
                    tmpl.get("synonym") or "",
                    tmpl.get("template_type") or "",
                    rel,
                )
            )

    return rows


def _collect_metadata_tables(base_path: str, **flags) -> dict[str, list[tuple]]:
    """Таблицы описателей (``_metadata_tables``; флаги — те же). v1.51.0: в задаче сборки (``_warm_enabled``) каждый
    раздел сборщика прогревает на окно вперёд ровно файлы, которые читает, в порядке чтения (``_WarmSections``);
    выход — и при исключении — останавливает прогрев и дожидается его потоков."""
    with _WarmSections() as warm:
        return _metadata_tables(base_path, warm, **flags)


def _metadata_tables(
    base_path: str,
    warm: _WarmSections,
    *,
    collect_es: bool = True,
    collect_sj: bool = True,
    collect_fo: bool = True,
    collect_enums: bool = True,
    collect_subs: bool = True,
    collect_http: bool = True,
    collect_ws: bool = True,
    collect_xdto: bool = True,
    collect_attrs_categories: set[str] | None = None,
    collect_exchange_plans: bool = True,
    collect_defined_types: bool = True,
    collect_pvh_types: bool = True,
    collect_metadata_refs_categories: set[str] | None = None,
    collect_common_modules: bool = True,
    collect_constants: bool = True,
    collect_templates: bool = True,
) -> dict[str, list[tuple]]:
    """Scan and parse metadata XMLs selectively.

    By default (all flags True, collect_attrs_categories=None) collects everything.
    When *collect_attrs_categories* is ``None`` all ``_ATTR_CATEGORIES`` are scanned;
    when it is an empty ``set()`` object_attributes/predefined_items are skipped;
    when it contains specific categories only those are scanned.

    *collect_metadata_refs_categories* — same pattern for metadata_references rows;
    None means full collection (all known top-level categories).

    Returns dict with keys: event_subscriptions, scheduled_jobs, functional_options,
    enum_values, subsystem_content, http_services, web_services, xdto_packages,
    object_attributes, predefined_items, metadata_references, exchange_plan_content,
    defined_types, characteristic_types.
    Each value is a list of tuples ready for INSERT.
    """
    from rlm_tools_bsl.bsl_xml_parsers import (
        canonicalize_object_ref,
        canonicalize_type_ref,
        parse_command_parameter_type,
        parse_defined_type,
        parse_enum_xml,
        parse_event_subscription_xml,
        parse_exchange_plan_content,
        parse_common_module_props,
        parse_constant_xml,
        parse_functional_option_xml,
        parse_http_service_xml,
        parse_metadata_xml,
        parse_predefined_items,
        parse_pvh_characteristics,
        parse_scheduled_job_xml,
        parse_web_service_xml,
        parse_xdto_package_xml,
        parse_xdto_types,
    )

    base = Path(base_path)
    result: dict[str, list[tuple]] = {
        "event_subscriptions": [],
        "scheduled_jobs": [],
        "functional_options": [],
        "enum_values": [],
        "subsystem_content": [],
        "http_services": [],
        "web_services": [],
        "xdto_packages": [],
        "object_attributes": [],
        "predefined_items": [],
        "metadata_references": [],
        "exchange_plan_content": [],
        "defined_types": [],
        "characteristic_types": [],
        # v16 — объявленный состав конфигурации
        "declared_register_records": [],
        "role_flags": [],
        "role_exclusions": [],
        "common_module_props": [],
        "constants": [],
        "templates": [],
    }

    # Active set of source_categories for metadata_references rows.
    # None means: include everything from triggered set.
    _active_ref_cats: set[str] | None = collect_metadata_refs_categories

    def _ref_allowed(cat: str) -> bool:
        if _active_ref_cats is None:
            return cat in _METADATA_REFERENCES_TRIGGER_CATEGORIES
        return cat in _active_ref_cats

    def _emit_refs(
        parsed_refs: list[dict],
        source_object: str,
        source_category: str,
        rel_path: str,
        content_lines: list[str] | None = None,
    ) -> None:
        """Append parsed parser-level references to result['metadata_references']."""
        if not parsed_refs or not _ref_allowed(source_category):
            return
        type_prefix = _CATEGORY_TO_TYPE_PREFIX.get(source_category, source_category)
        used_in_root = f"{type_prefix}.{source_object}"
        # Индекс якорей строится ОДИН раз на файл: порядок отдачи ссылок парсером не
        # совпадает с порядком в документе, поэтому резолв идёт по ключу, а не по позиции.
        anchor = _ref_anchor_index(content_lines)
        for ref in parsed_refs:
            ref_object = ref.get("ref_object", "")
            if not ref_object:
                continue
            suffix = ref.get("used_in_suffix", "")
            used_in = f"{used_in_root}.{suffix}" if suffix else used_in_root
            line = anchor.line_for(ref)
            result["metadata_references"].append(
                (
                    source_object,
                    source_category,
                    ref_object,
                    ref.get("ref_kind", ""),
                    used_in,
                    rel_path,
                    line,
                )
            )

    def _read(fp: Path) -> str | None:
        try:
            return fp.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return None

    def _glob_xml(category: str) -> list[Path]:
        files: list[Path] = []
        cat_dir = base / category
        if not cat_dir.is_dir():
            return files
        for fp in cat_dir.rglob("*"):
            if fp.suffix.lower() in (".xml", ".mdo") and fp.is_file():
                files.append(fp)
        return files

    # EventSubscriptions
    # v1.51.0: у каждого раздела — прогрев ровно его файлов в порядке чтения (`warm.section`; вне задачи сборки — тот
    # же список без прогрева).
    for fp in warm.section(_glob_xml("EventSubscriptions")) if collect_es else []:
        content = _read(fp)
        if not content:
            continue
        parsed = parse_event_subscription_xml(content)
        if not parsed or not parsed.get("name"):
            continue
        handler = parsed.get("handler") or ""
        parts = handler.rsplit(".", 1)
        handler_module = parts[0].replace("CommonModule.", "") if len(parts) > 1 else ""
        handler_procedure = parts[-1] if parts else ""
        source_types = parsed.get("source_types") or []
        source_type_sets = parsed.get("source_type_sets") or []
        rel = fp.relative_to(base).as_posix()
        result["event_subscriptions"].append(
            (
                parsed["name"],
                parsed.get("synonym") or "",
                parsed.get("event") or "",
                handler_module,
                handler_procedure,
                json.dumps(source_types, ensure_ascii=False),
                len(source_types),
                rel,
                json.dumps(source_type_sets, ensure_ascii=False),
            )
        )
        # Emit metadata_references for each source type (v1.47.0 — и для набора `DefinedType.X`)
        if _ref_allowed("EventSubscriptions"):
            result["metadata_references"].extend(_event_subscription_source_rows(parsed, rel))

    # ScheduledJobs
    for fp in warm.section(_glob_xml("ScheduledJobs")) if collect_sj else []:
        content = _read(fp)
        if not content:
            continue
        parsed = parse_scheduled_job_xml(content)
        if not parsed or not parsed.get("name"):
            continue
        method_name = parsed.get("method_name") or ""
        parts = method_name.rsplit(".", 1)
        handler_module = parts[0].replace("CommonModule.", "") if len(parts) > 1 else ""
        handler_procedure = parts[-1] if parts else ""
        restart = parsed.get("restart_on_failure") or {}
        rel = fp.relative_to(base).as_posix()
        result["scheduled_jobs"].append(
            (
                parsed["name"],
                parsed.get("synonym") or "",
                method_name,
                handler_module,
                handler_procedure,
                1 if parsed.get("use", True) else 0,
                1 if parsed.get("predefined", False) else 0,
                restart.get("count", 0),
                restart.get("interval", 0),
                rel,
            )
        )

    # FunctionalOptions
    for fp in warm.section(_glob_xml("FunctionalOptions")) if collect_fo else []:
        content = _read(fp)
        if not content:
            continue
        parsed = parse_functional_option_xml(content)
        if not parsed or not parsed.get("name"):
            continue
        fo_content = parsed.get("content") or []
        rel = fp.relative_to(base).as_posix()
        result["functional_options"].append(
            (
                parsed["name"],
                parsed.get("synonym") or "",
                parsed.get("location") or "",
                json.dumps(fo_content, ensure_ascii=False),
                rel,
            )
        )
        # Emit metadata_references for each content object. v1.50.0 (П10, У4, Д8): цель — ОБЪЕКТ любого из 47 видов
        # (`canonicalize_object_ref`: путь члена — объект, вложенная подсистема — последняя в цепочке); одна строка на
        # (ФО, отношение, объект) — состав и хранение отдельно, как у критерия отбора (тип и состав).
        if _ref_allowed("FunctionalOptions"):
            fo_seen: set[str] = set()
            for ref_str in fo_content:
                canon = canonicalize_object_ref(ref_str)
                if canon and canon not in fo_seen:
                    fo_seen.add(canon)
                    result["metadata_references"].append(
                        (
                            parsed["name"],
                            "FunctionalOptions",
                            canon,
                            "functional_option_content",
                            f"FunctionalOption.{parsed['name']}.Content",
                            rel,
                            None,
                        )
                    )
        # Emit reference for storage location (Constant.X / InformationRegister.X)
        loc = parsed.get("location") or ""
        if loc and _ref_allowed("FunctionalOptions"):
            parts = loc.split(".")
            if len(parts) >= 2:
                canon = canonicalize_object_ref(loc)
                if canon:
                    result["metadata_references"].append(
                        (
                            parsed["name"],
                            "FunctionalOptions",
                            canon,
                            "functional_option_content",
                            f"FunctionalOption.{parsed['name']}.Location",
                            rel,
                            None,
                        )
                    )

    # --- v16: свойства общих модулей ---
    # v1.47.0: общий перечислитель описателей (`_iter_category_descriptors`) — тот же, что у циклов реквизитов,
    # ПВХ и констант; прежнее замыкание `_iter_flat_objects` было второй реализацией того же факта.
    for obj_name, fp in (
        warm.section(_iter_category_descriptors(base, "CommonModules"), _SECOND) if collect_common_modules else []
    ):
        content = _read(fp)
        if not content:
            continue
        parsed = parse_common_module_props(content)
        if not parsed or not parsed.get("name"):
            continue
        rel = fp.relative_to(base).as_posix()
        result["common_module_props"].append(
            (
                parsed["name"],
                1 if parsed["global_"] else 0,
                1 if parsed["server"] else 0,
                1 if parsed["server_call"] else 0,
                1 if parsed["privileged"] else 0,
                1 if parsed["external_connection"] else 0,
                1 if parsed["client_managed"] else 0,
                1 if parsed["client_ordinary"] else 0,
                parsed.get("return_values_reuse") or "",
                rel,
            )
        )

    # --- v16: константы (имя, синоним, ТИП ЗНАЧЕНИЯ) ---
    # v1.47.0: и ссылки описателя константы (`Constant.X.Type` — тип значения) — тем же проходом, один `_read`
    # на описатель. Строка `constants` — под `collect_constants`, ссылки — под единственным гейтом
    # `_ref_allowed("Constants")` (правило «гейт ссылок ровно один»); реквизитов у константы нет.
    constants_refs = _ref_allowed("Constants")
    for obj_name, fp in (
        warm.section(_iter_category_descriptors(base, "Constants"), _SECOND)
        if collect_constants or constants_refs
        else []
    ):
        content = _read(fp)
        if not content:
            continue
        rel = fp.relative_to(base).as_posix()
        if constants_refs:
            try:
                parsed_metadata = parse_metadata_xml(content)
            except Exception:
                parsed_metadata = None
            if parsed_metadata:
                _emit_refs(
                    parsed_metadata.get("references", []),
                    obj_name,
                    "Constants",
                    rel,
                    content_lines=content.splitlines(),
                )
        if not collect_constants:
            continue
        parsed = parse_constant_xml(content)
        if not parsed or not parsed.get("name"):
            continue
        result["constants"].append((parsed["name"], parsed.get("synonym") or "", parsed.get("value_type") or "", rel))

    # --- v16: макеты (три раскладки, а не две) ---
    if collect_templates:
        result["templates"].extend(_collect_templates(base, _read, warm))

    # Enums
    for fp in warm.section(_glob_xml("Enums")) if collect_enums else []:
        content = _read(fp)
        if not content:
            continue
        parsed = parse_enum_xml(content)
        if not parsed or not parsed.get("name"):
            continue
        rel = fp.relative_to(base).as_posix()
        result["enum_values"].append(
            (
                parsed["name"],
                parsed.get("synonym") or "",
                json.dumps(parsed.get("values", []), ensure_ascii=False),
                rel,
            )
        )

    # Subsystems
    for fp in warm.section(_glob_xml("Subsystems")) if collect_subs else []:
        content = _read(fp)
        if not content:
            continue
        # Битый XML одного файла не должен ронять весь сбор подсистем.
        try:
            parsed = parse_metadata_xml(content)
        except Exception as exc:
            logger.warning("subsystems collector: skipping malformed %s: %s", fp, exc)
            continue
        if parsed is None:
            # parse_metadata_xml глотает ParseError в None (Finding #5) — сохраняем warning,
            # иначе битый XML тихо пропадёт в `if not parsed` ниже.
            logger.warning("subsystems collector: skipping malformed %s (parser returned None)", fp)
            continue
        if not parsed or parsed.get("object_type") != "Subsystem":
            continue
        sub_name = parsed.get("name", "")
        sub_synonym = parsed.get("synonym", "")
        sub_content = parsed.get("content", [])
        rel = fp.relative_to(base).as_posix()
        for obj_ref in sub_content:
            result["subsystem_content"].append(
                (
                    sub_name,
                    sub_synonym,
                    obj_ref,
                    rel,
                )
            )
            if _ref_allowed("Subsystems"):
                # v1.50.0 (П5, Д7): цель — объект любого из 47 видов (общая картинка, элемент стиля, XDTO-пакет…);
                # UUID-элемент состава объектом не становится.
                canon = canonicalize_object_ref(obj_ref)
                if canon:
                    result["metadata_references"].append(
                        (
                            sub_name,
                            "Subsystems",
                            canon,
                            "subsystem_content",
                            f"Subsystem.{sub_name}.Content",
                            rel,
                            None,
                        )
                    )

    # HTTPServices
    for fp in warm.section(_glob_xml("HTTPServices")) if collect_http else []:
        content = _read(fp)
        if not content:
            continue
        parsed = parse_http_service_xml(content)
        if not parsed or not parsed.get("name"):
            continue
        rel = fp.relative_to(base).as_posix()
        result["http_services"].append(
            (
                parsed["name"],
                parsed.get("root_url") or "",
                json.dumps(parsed.get("templates", []), ensure_ascii=False),
                rel,
            )
        )

    # WebServices
    for fp in warm.section(_glob_xml("WebServices")) if collect_ws else []:
        content = _read(fp)
        if not content:
            continue
        parsed = parse_web_service_xml(content)
        if not parsed or not parsed.get("name"):
            continue
        rel = fp.relative_to(base).as_posix()
        result["web_services"].append(
            (
                parsed["name"],
                parsed.get("namespace") or "",
                json.dumps(parsed.get("operations", []), ensure_ascii=False),
                rel,
            )
        )

    # XDTOPackages
    for fp in warm.section(_glob_xml("XDTOPackages"), _xdto_warm_paths) if collect_xdto else []:
        content = _read(fp)
        if not content:
            continue
        parsed = parse_xdto_package_xml(content)
        if not parsed or not parsed.get("name"):
            continue
        # For EDT: check for sibling Package.xdto
        if fp.suffix.lower() == ".mdo":
            xdto_path = fp.parent / "Package.xdto"
            if xdto_path.exists():
                xdto_content = _read(xdto_path)
                if xdto_content:
                    parsed["types"] = parse_xdto_types(xdto_content)
        rel = fp.relative_to(base).as_posix()
        result["xdto_packages"].append(
            (
                parsed["name"],
                parsed.get("namespace") or "",
                json.dumps(parsed.get("types", []), ensure_ascii=False),
                rel,
            )
        )

    # --- Level-11: Object attributes (реквизиты, измерения, ресурсы, колонки ТЧ) ---
    # NB: _find_metadata_xml + _CF_XML_HINTS теперь module-level (см. начало файла)
    # — нужны и pointwise-пути в _update_git_fast.

    # Determine which attribute categories to scan
    _active_attr_cats = set(_ATTR_CATEGORIES) if collect_attrs_categories is None else collect_attrs_categories

    for category in _ATTR_CATEGORIES:
        if category not in _active_attr_cats:
            continue
        # v1.47.0: и объект выгрузки Конфигуратора без каталога (только `Категория/Имя.xml`) — прежде цикл
        # шёл по каталогам объектов и его реквизиты и ссылки в индекс не попадали.
        for obj_name, xml_path in warm.section(_iter_category_descriptors(base, category), _SECOND):
            content = _read(xml_path)
            if not content:
                continue
            try:
                parsed = parse_metadata_xml(content)
            except Exception:
                continue
            if not parsed:
                continue

            rel = xml_path.relative_to(base).as_posix()

            # Emit metadata_references from parser (attributes, owners, based_on, forms, etc.)
            # Pass content lines so attribute-level refs get an approximate line number.
            _emit_refs(
                parsed.get("references", []),
                obj_name,
                category,
                rel,
                content_lines=content.splitlines(),
            )

            # v16 (Задача 7): ОБЪЯВЛЕННЫЙ состав движений документа. Отдельная
            # таблица — класть строки в register_movements нельзя: это молча
            # изменило бы каждый существующий счётчик (erp_mechanisms /
            # manager_tables / adapted) и ответ find_register_writers.
            if category == "Documents":
                doc_ref = f"Document.{obj_name}"
                for reg_ref in parsed.get("register_records") or []:
                    result["declared_register_records"].append((doc_ref, reg_ref, rel))

            # v1.47.0: общий построитель строк с точечным путём (`_insert_attributes_for_object`).
            result["object_attributes"].extend(_object_attribute_rows(obj_name, category, parsed, rel))

    # v1.47.0: отдельного цикла `based_on` для `_BASED_ON_EXTRA_CATEGORIES` больше нет — все пять его категорий в
    # общем цикле `_ATTR_CATEGORIES` выше (иначе строки `based_on` задвоились бы). Ловушка гейта прежнего цикла
    # (selective-ветка считает `attrs_cats = changed ∩ (_ATTR_CATEGORIES | _PREDEFINED_CATEGORIES)`, и категория вне
    # этих списков не собиралась бы никогда, хотя её ссылки DELETE уже снёс) снята по построению: категории в списке.

    # v1.47.0: журналы документов и критерии отбора — описатель даёт ссылки (`document_journal_content`,
    # `filter_criterion_type`, `filter_criterion_content`), реквизитов у них нет. Единственный гейт —
    # `_ref_allowed(category)`: обе категории — в `_METADATA_REFERENCES_TRIGGER_CATEGORIES`, и bulk-fallback по
    # категории их строки стирает и собирает заново.
    for category in _REFS_ONLY_CATEGORIES:
        if not _ref_allowed(category):
            continue
        for obj_name, xml_path in warm.section(_iter_category_descriptors(base, category), _SECOND):
            content = _read(xml_path)
            if not content:
                continue
            try:
                parsed = parse_metadata_xml(content)
            except Exception:
                continue
            if not parsed:
                continue
            _emit_refs(
                parsed.get("references", []),
                obj_name,
                category,
                xml_path.relative_to(base).as_posix(),
                content_lines=content.splitlines(),
            )

    # --- Level-11: Predefined items (ПВХ, справочники, планы счетов) ---
    _active_predef_cats = (
        set(_PREDEFINED_CATEGORIES)
        if collect_attrs_categories is None
        else (collect_attrs_categories & set(_PREDEFINED_CATEGORIES))
    )
    for category in _PREDEFINED_CATEGORIES:
        if category not in _active_predef_cats:
            continue
        cat_dir = base / category
        if not cat_dir.is_dir():
            continue
        for obj_dir in warm.section(sorted(cat_dir.iterdir()), _predefined_warm_paths):
            if not obj_dir.is_dir():
                continue
            obj_name = obj_dir.name

            # CF: Ext/Predefined.xml
            predef_path = obj_dir / "Ext" / "Predefined.xml"
            predef_items_list = None
            rel = ""
            if predef_path.is_file():
                content = _read(predef_path)
                if content:
                    predef_items_list = parse_predefined_items(content)
                rel = predef_path.relative_to(base).as_posix()
            else:
                # EDT: predefined section inside .mdo
                mdo_path = obj_dir / f"{obj_name}.mdo"
                if mdo_path.is_file():
                    content = _read(mdo_path)
                    if content:
                        predef_items_list = parse_predefined_items(content)
                    rel = mdo_path.relative_to(base).as_posix()
                else:
                    continue

            if not predef_items_list:
                continue

            for item in predef_items_list:
                types_json = json.dumps(item.get("types", []), ensure_ascii=False)
                result["predefined_items"].append(
                    (
                        obj_name,
                        category,
                        item.get("name", ""),
                        item.get("synonym", ""),
                        item.get("code", ""),
                        types_json,
                        1 if item.get("is_folder") else 0,
                        rel,
                    )
                )
                # Emit predefined_characteristic_type refs
                if _ref_allowed(category):
                    for type_str in item.get("types", []):
                        canon = canonicalize_type_ref(type_str)
                        if canon:
                            result["metadata_references"].append(
                                (
                                    obj_name,
                                    category,
                                    canon,
                                    "predefined_characteristic_type",
                                    f"{_CATEGORY_TO_TYPE_PREFIX.get(category, category)}.{obj_name}.PredefinedItem.{item.get('name', '')}.Type",
                                    rel,
                                    None,
                                )
                            )

    # ExchangePlans (specialised + metadata_references)
    if collect_exchange_plans:
        ep_dir = base / "ExchangePlans"
        if ep_dir.is_dir():
            for plan_dir in warm.section(sorted(ep_dir.iterdir()), _exchange_plan_warm_paths):
                if not plan_dir.is_dir():
                    continue
                plan_name = plan_dir.name
                # CF: Ext/Content.xml; EDT: <plan>.mdo (inline content)
                content_files: list[Path] = []
                cf_content = plan_dir / "Ext" / "Content.xml"
                if cf_content.is_file():
                    content_files.append(cf_content)
                mdo_path = plan_dir / f"{plan_name}.mdo"
                if mdo_path.is_file():
                    content_files.append(mdo_path)
                for cfp in content_files:
                    text = _read(cfp)
                    if not text:
                        continue
                    items = parse_exchange_plan_content(text)
                    if not items:
                        continue
                    rel = cfp.relative_to(base).as_posix()
                    for item in items:
                        ref_str = item.get("ref", "")
                        ar = 1 if item.get("auto_record") else 0
                        canon = canonicalize_type_ref(ref_str)
                        result["exchange_plan_content"].append(
                            (
                                plan_name,
                                canon or ref_str,
                                ar,
                                rel,
                            )
                        )
                        if canon and _ref_allowed("ExchangePlans"):
                            result["metadata_references"].append(
                                (
                                    plan_name,
                                    "ExchangePlans",
                                    canon,
                                    "exchange_plan_content",
                                    f"ExchangePlan.{plan_name}.Content",
                                    rel,
                                    None,
                                )
                            )

    # DefinedTypes (specialised + metadata_references)
    if collect_defined_types:
        from rlm_tools_bsl.bsl_xml_parsers import _XS_TYPE_MAP, _strip_ns_prefix

        def _normalize_dt_type(type_str: str) -> str:
            """Canonical metadata ref OR primitive (Number/String/...) — never empty.

            Handles three input shapes: "xs:decimal" (raw EDT), "decimal" (CF parser
            already stripped the prefix), and metadata refs like "CatalogRef.X".
            """
            canon = canonicalize_type_ref(type_str)
            if canon:
                return canon
            stripped = type_str.strip()
            mapped = _XS_TYPE_MAP.get(stripped)
            if mapped:
                return mapped
            # CF parser already stripped "xs:" — try with prefix re-attached.
            mapped = _XS_TYPE_MAP.get(f"xs:{stripped}")
            if mapped:
                return mapped
            return _strip_ns_prefix(stripped)

        def _process_defined_type(text: str, rel: str) -> None:
            parsed = parse_defined_type(text)
            if not parsed:
                return
            stored_types: list[str] = []
            for type_str in parsed.get("types", []):
                normalized = _normalize_dt_type(type_str)
                if normalized:
                    stored_types.append(normalized)
                # Only canonical metadata refs go into the reverse-index
                canon = canonicalize_type_ref(type_str)
                if canon and _ref_allowed("DefinedTypes"):
                    result["metadata_references"].append(
                        (
                            parsed["name"],
                            "DefinedTypes",
                            canon,
                            "defined_type_content",
                            f"DefinedType.{parsed['name']}.Type",
                            rel,
                            None,
                        )
                    )
            result["defined_types"].append((parsed["name"], json.dumps(stored_types, ensure_ascii=False), rel))

        dt_dir = base / "DefinedTypes"
        if dt_dir.is_dir():
            for fp in warm.section(sorted(dt_dir.iterdir()), _defined_type_warm_paths):
                if fp.is_file() and fp.suffix.lower() == ".xml":
                    # CF format: DefinedTypes/<Name>.xml
                    text = _read(fp)
                    if text:
                        _process_defined_type(text, fp.relative_to(base).as_posix())
                elif fp.is_dir():
                    # EDT: DefinedTypes/<Name>/<Name>.mdo
                    mdo_path = fp / f"{fp.name}.mdo"
                    if mdo_path.is_file():
                        text = _read(mdo_path)
                        if text:
                            _process_defined_type(text, mdo_path.relative_to(base).as_posix())

    # ChartsOfCharacteristicTypes (specialised characteristic_types + Type refs)
    if collect_pvh_types:
        # v1.47.0: тот же перечислитель описателей, что у цикла реквизитов (и ПВХ выгрузки Конфигуратора без
        # каталога — только `ChartsOfCharacteristicTypes/Имя.xml`).
        for _obj_name, xml_path in warm.section(
            _iter_category_descriptors(base, "ChartsOfCharacteristicTypes"), _SECOND
        ):
            text = _read(xml_path)
            if not text:
                continue
            parsed_pvh = parse_pvh_characteristics(text)
            if not parsed_pvh:
                continue
            rel = xml_path.relative_to(base).as_posix()
            canonical_refs = []
            for type_str in parsed_pvh.get("types", []):
                canon = canonicalize_type_ref(type_str)
                if canon:
                    canonical_refs.append(canon)
            result["characteristic_types"].append(
                (parsed_pvh["pvh_name"], json.dumps(canonical_refs, ensure_ascii=False), rel)
            )
            # Refs already emitted via parse_metadata_xml.references for the same object;
            # but only if ChartsOfCharacteristicTypes was processed via the attributes loop.
            # We don't double-emit characteristic_type refs here to avoid duplicates.

    # CommonCommands and per-object commands → command_parameter_type. v17: внешний gate —
    # единый перечень владельцев _CMD_HOST_CATS (прежний список не знал Reports/DataProcessors, и
    # выборочный сбор {DataProcessors} этот блок пропускал целиком).
    if _ref_allowed("CommonCommands") or any(_ref_allowed(cat) for cat in _CMD_HOST_CATS):
        # CommonCommands
        common_cmd_dir = base / "CommonCommands"
        if common_cmd_dir.is_dir() and _ref_allowed("CommonCommands"):
            for fp in warm.section(sorted(common_cmd_dir.iterdir()), _common_command_files):
                for cfp in _common_command_files(fp):
                    text = _read(cfp)
                    if not text:
                        continue
                    parsed_cmds = parse_command_parameter_type(text)
                    if not parsed_cmds:
                        continue
                    rel = cfp.relative_to(base).as_posix()
                    for ref_dict in parsed_cmds:
                        canon = ref_dict.get("ref_object", "")
                        cmd_name = ref_dict.get("command_name", "") or fp.stem
                        if canon:
                            result["metadata_references"].append(
                                (
                                    cmd_name,
                                    "CommonCommands",
                                    canon,
                                    "command_parameter_type",
                                    f"CommonCommand.{cmd_name}.CommandParameterType",
                                    rel,
                                    None,
                                )
                            )

        # Per-object commands: описатель владельца (EDT .mdo; v1.47.0 — и CF <Категория>/<Имя>.xml)
        # + Catalogs/X/Commands/*.xml | Y/Y.command.
        # Общий построитель с точечным обновлением (_emit_object_command_refs): одно правило.
        for category in _CMD_HOST_CATS:
            if not _ref_allowed(category):
                continue
            cat_dir = base / category
            if not cat_dir.is_dir():
                continue
            for obj_dir in warm.section(
                sorted(cat_dir.iterdir()), functools.partial(_object_command_warm_paths, category)
            ):
                if obj_dir.is_dir():
                    result["metadata_references"].extend(_object_command_ref_rows(base, category, obj_dir))

    return result


# v16: INSERT новых таблиц объявленного состава — ЕДИНЫЙ источник на все пути
# вставки (полная сборка, полный скан update, selective git fast path).
_V16_TABLE_INSERT_SQL: dict[str, str] = {
    "declared_register_records": (
        "INSERT INTO declared_register_records (document_ref, register_ref, file) VALUES (?, ?, ?)"
    ),
    "common_module_props": (
        "INSERT INTO common_module_props (module_name, global_, server, server_call, privileged, "
        "external_connection, client_managed, client_ordinary, return_values_reuse, file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    ),
    "constants": "INSERT INTO constants (name, synonym, value_type, file) VALUES (?, ?, ?, ?)",
    "templates": ("INSERT INTO templates (owner_ref, name, synonym, template_type, file) VALUES (?, ?, ?, ?, ?)"),
}

# Категория, изменение которой обязано перечитать таблицу целиком.
# `templates` в карту НЕ входит: макет принадлежит ЛЮБОЙ категории-владельцу, и
# привязать его к одной нельзя — правило инвалидации у него своё (см.
# `_v16_template_trigger`).
# Имя флага в запросе агента → КОЛОНКА. Белый список: значение уезжает в SQL
# как имя колонки, и строить его из пользовательского ввода нельзя.
_COMMON_MODULE_FLAG_COLUMNS: dict[str, str] = {
    "global": "global_",
    "global_": "global_",
    "server": "server",
    "server_call": "server_call",
    "servercall": "server_call",
    "privileged": "privileged",
    "external_connection": "external_connection",
    "externalconnection": "external_connection",
    "client_managed": "client_managed",
    "clientmanagedapplication": "client_managed",
    "client_ordinary": "client_ordinary",
    "clientordinaryapplication": "client_ordinary",
}

_V16_TABLE_CATEGORY_MAP: dict[str, str] = {
    "common_module_props": "CommonModules",
    "constants": "Constants",
}


def _insert_v16_tables(conn: sqlite3.Connection, tables: dict[str, list[tuple]], only: set[str] | None = None) -> None:
    """DELETE+INSERT новых таблиц v16. ``only=None`` — все четыре."""
    for table, sql in _V16_TABLE_INSERT_SQL.items():
        if only is not None and table not in only:
            continue
        try:
            conn.execute(f"DELETE FROM {table}")  # noqa: S608
        except sqlite3.OperationalError:
            continue
        rows = tables.get(table)
        if rows:
            conn.executemany(sql, rows)


def _insert_metadata_tables(conn: sqlite3.Connection, tables: dict[str, list[tuple]]) -> None:
    """Insert Level-2 metadata into the database."""
    # Clear existing data
    conn.execute("DELETE FROM event_subscriptions")
    conn.execute("DELETE FROM scheduled_jobs")
    conn.execute("DELETE FROM functional_options")
    try:
        conn.execute("DELETE FROM enum_values")
    except sqlite3.OperationalError:
        pass

    if tables["event_subscriptions"]:
        conn.executemany(
            "INSERT INTO event_subscriptions "
            "(name, synonym, event, handler_module, handler_procedure, source_types, source_count, file, "
            "source_type_sets) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            tables["event_subscriptions"],
        )

    if tables["scheduled_jobs"]:
        conn.executemany(
            "INSERT INTO scheduled_jobs "
            "(name, synonym, method_name, handler_module, handler_procedure, "
            "use, predefined, restart_count, restart_interval, file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            tables["scheduled_jobs"],
        )

    if tables["functional_options"]:
        conn.executemany(
            "INSERT INTO functional_options (name, synonym, location, content, file) VALUES (?, ?, ?, ?, ?)",
            tables["functional_options"],
        )

    if tables.get("enum_values"):
        conn.executemany(
            "INSERT INTO enum_values (name, synonym, values_json, source_file) VALUES (?, ?, ?, ?)",
            tables["enum_values"],
        )

    try:
        conn.execute("DELETE FROM subsystem_content")
    except sqlite3.OperationalError:
        pass
    if tables.get("subsystem_content"):
        conn.executemany(
            "INSERT INTO subsystem_content (subsystem_name, subsystem_synonym, object_ref, file) VALUES (?, ?, ?, ?)",
            tables["subsystem_content"],
        )

    # Integration metadata
    for table in ("http_services", "web_services", "xdto_packages"):
        try:
            conn.execute(f"DELETE FROM {table}")
        except sqlite3.OperationalError:
            pass

    if tables.get("http_services"):
        conn.executemany(
            "INSERT INTO http_services (name, root_url, templates_json, file) VALUES (?, ?, ?, ?)",
            tables["http_services"],
        )
    if tables.get("web_services"):
        conn.executemany(
            "INSERT INTO web_services (name, namespace, operations_json, file) VALUES (?, ?, ?, ?)",
            tables["web_services"],
        )
    if tables.get("xdto_packages"):
        conn.executemany(
            "INSERT INTO xdto_packages (name, namespace, types_json, file) VALUES (?, ?, ?, ?)",
            tables["xdto_packages"],
        )

    # Object attributes
    try:
        conn.execute("DELETE FROM object_attributes")
    except sqlite3.OperationalError:
        pass
    if tables.get("object_attributes"):
        conn.executemany(
            "INSERT INTO object_attributes "
            "(object_name, category, attr_name, attr_synonym, attr_type, attr_kind, ts_name, source_file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            tables["object_attributes"],
        )

    # Predefined items
    try:
        conn.execute("DELETE FROM predefined_items")
    except sqlite3.OperationalError:
        pass
    if tables.get("predefined_items"):
        conn.executemany(
            "INSERT INTO predefined_items "
            "(object_name, category, item_name, item_synonym, item_code, types_json, is_folder, source_file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            tables["predefined_items"],
        )

    # Level-12: metadata_references + 3 specialised tables (v1.9.0)
    for table in ("metadata_references", "exchange_plan_content", "defined_types", "characteristic_types"):
        try:
            conn.execute(f"DELETE FROM {table}")  # noqa: S608
        except sqlite3.OperationalError:
            pass
    if tables.get("metadata_references"):
        conn.executemany(
            "INSERT INTO metadata_references "
            "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            tables["metadata_references"],
        )
    if tables.get("exchange_plan_content"):
        conn.executemany(
            "INSERT INTO exchange_plan_content (plan_name, object_ref, auto_record, path) VALUES (?, ?, ?, ?)",
            tables["exchange_plan_content"],
        )
    if tables.get("defined_types"):
        conn.executemany(
            "INSERT INTO defined_types (name, type_refs_json, path) VALUES (?, ?, ?)",
            tables["defined_types"],
        )
    if tables.get("characteristic_types"):
        conn.executemany(
            "INSERT INTO characteristic_types (pvh_name, type_refs_json, path) VALUES (?, ?, ?)",
            tables["characteristic_types"],
        )

    # v16: объявленный состав конфигурации
    _insert_v16_tables(conn, tables)


def _insert_metadata_tables_selective(
    conn: sqlite3.Connection,
    tables: dict[str, list[tuple]],
    changed_categories: set[str],
) -> None:
    """Insert Level-2 metadata selectively — only categories present in *changed_categories*.

    Tables without a ``category`` column (event_subscriptions, scheduled_jobs, etc.)
    are DELETE-d entirely when their trigger category is in *changed_categories*.
    Tables with a ``category`` column are DELETE-d per-category.
    """
    # Category-independent tables: full DELETE + INSERT when flag is on
    _TABLE_CATEGORY_MAP: dict[str, str] = {
        "event_subscriptions": "EventSubscriptions",
        "scheduled_jobs": "ScheduledJobs",
        "functional_options": "FunctionalOptions",
        "enum_values": "Enums",
        "subsystem_content": "Subsystems",
        "http_services": "HTTPServices",
        "web_services": "WebServices",
        "xdto_packages": "XDTOPackages",
        "exchange_plan_content": "ExchangePlans",
        "defined_types": "DefinedTypes",
        "characteristic_types": "ChartsOfCharacteristicTypes",
    }
    _TABLE_INSERT_SQL: dict[str, str] = {
        "event_subscriptions": (
            "INSERT INTO event_subscriptions "
            "(name, synonym, event, handler_module, handler_procedure, source_types, source_count, file, "
            "source_type_sets) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        ),
        "scheduled_jobs": (
            "INSERT INTO scheduled_jobs "
            "(name, synonym, method_name, handler_module, handler_procedure, "
            "use, predefined, restart_count, restart_interval, file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        ),
        "functional_options": "INSERT INTO functional_options (name, synonym, location, content, file) VALUES (?, ?, ?, ?, ?)",
        "enum_values": "INSERT INTO enum_values (name, synonym, values_json, source_file) VALUES (?, ?, ?, ?)",
        "subsystem_content": "INSERT INTO subsystem_content (subsystem_name, subsystem_synonym, object_ref, file) VALUES (?, ?, ?, ?)",
        "http_services": "INSERT INTO http_services (name, root_url, templates_json, file) VALUES (?, ?, ?, ?)",
        "web_services": "INSERT INTO web_services (name, namespace, operations_json, file) VALUES (?, ?, ?, ?)",
        "xdto_packages": "INSERT INTO xdto_packages (name, namespace, types_json, file) VALUES (?, ?, ?, ?)",
        "exchange_plan_content": (
            "INSERT INTO exchange_plan_content (plan_name, object_ref, auto_record, path) VALUES (?, ?, ?, ?)"
        ),
        "defined_types": "INSERT INTO defined_types (name, type_refs_json, path) VALUES (?, ?, ?)",
        "characteristic_types": "INSERT INTO characteristic_types (pvh_name, type_refs_json, path) VALUES (?, ?, ?)",
    }

    for table_name, trigger_cat in _TABLE_CATEGORY_MAP.items():
        if trigger_cat not in changed_categories:
            continue
        try:
            conn.execute(f"DELETE FROM {table_name}")  # noqa: S608
        except sqlite3.OperationalError:
            pass
        rows = tables.get(table_name)
        if rows:
            conn.executemany(_TABLE_INSERT_SQL[table_name], rows)

    # v16: CommonModules / Constants — своя категория у каждой таблицы.
    _v16_refresh = {t for t, cat in _V16_TABLE_CATEGORY_MAP.items() if cat in changed_categories}
    # `declared_register_records` привязан к Documents; `templates` — к ЛЮБОЙ
    # категории-владельцу, поэтому перечитывается при изменении любой из них.
    # Обе таблицы малы относительно полной сборки, а «обновить не ту строку или
    # ни одной» дороже лишнего перечитывания.
    if "Documents" in changed_categories:
        _v16_refresh.add("declared_register_records")
    if changed_categories:
        _v16_refresh.add("templates")
    if _v16_refresh:
        _insert_v16_tables(conn, tables, only=_v16_refresh)

    # Category-aware tables: DELETE by category
    for cat in changed_categories:
        try:
            conn.execute("DELETE FROM object_attributes WHERE category = ?", (cat,))
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("DELETE FROM predefined_items WHERE category = ?", (cat,))
        except sqlite3.OperationalError:
            pass

    if tables.get("object_attributes"):
        conn.executemany(
            "INSERT INTO object_attributes "
            "(object_name, category, attr_name, attr_synonym, attr_type, attr_kind, ts_name, source_file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            tables["object_attributes"],
        )
    if tables.get("predefined_items"):
        conn.executemany(
            "INSERT INTO predefined_items "
            "(object_name, category, item_name, item_synonym, item_code, types_json, is_folder, source_file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            tables["predefined_items"],
        )

    # Category-aware DELETE for metadata_references (v1.9.0). v1.47.0: строки форм (`_FORM_SOURCE_REF_KINDS`) пишет шаг
    # `form_elements` — правка описателя их не стирает (иначе bulk-fallback категории терял бы ссылки её форм).
    # v1.50.0 (П7): и строки запросов СКД (`_SEPARATE_STEP_REF_KINDS`) — их пишет шаг макетов.
    triggered_ref_cats = _METADATA_REFERENCES_TRIGGER_CATEGORIES & changed_categories
    if triggered_ref_cats:
        placeholders = ",".join("?" for _ in triggered_ref_cats)
        try:
            conn.execute(
                f"DELETE FROM metadata_references WHERE source_category IN ({placeholders}) "  # noqa: S608
                f"AND ref_kind NOT IN {_SEPARATE_STEP_REF_KINDS_SQL}",
                tuple(triggered_ref_cats),
            )
        except sqlite3.OperationalError:
            pass
    if tables.get("metadata_references"):
        try:
            conn.executemany(
                "INSERT INTO metadata_references "
                "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                tables["metadata_references"],
            )
        except sqlite3.OperationalError:
            pass


# ---------------------------------------------------------------------------
# Pointwise incremental refresh — per-object updates inside git fast path
# ---------------------------------------------------------------------------
# Architecture: see plan tmp/wiggly-hopping-ember.md.  These helpers replace the
# category-wide DELETE+rescan in _update_git_fast for a narrow whitelist of
# categories so that touching one object does not trigger a 1000-object scan.


class PointwiseRefreshFailed(Exception):
    """Raised inside _refresh_object* when a single-object update cannot
    complete (missing/empty file, parse error, ...).  The dispatcher rolls
    back the SAVEPOINT and routes the category to the bulk fallback path.
    """

    def __init__(self, category: str, object_name: str, reason: str) -> None:
        super().__init__(f"{category}/{object_name}: {reason}")
        self.category = category
        self.object_name = object_name
        self.reason = reason


class _PointwiseTelemetry:
    """Lightweight counter aggregator used for one INFO line per update."""

    def __init__(self) -> None:
        self.pointwise_categories = 0
        self.pointwise_objects = 0
        self.fallback_categories = 0
        self.reasons: dict[str, int] = {}

    def note_pointwise(self, _category: str, n_objects: int) -> None:
        self.pointwise_categories += 1
        self.pointwise_objects += n_objects

    def note_fallback(self, _category: str, reason: str, _exc: Exception | None = None) -> None:
        self.fallback_categories += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1


def _read_text(fp: Path) -> str | None:
    try:
        return fp.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def _resolve_object_from_path(rel_path: str, base_path: str) -> tuple[str | None, str | None]:
    """Resolve metadata path → (category, object_name).

    Использует parse_bsl_path как primary, но НЕ ограничивается им: parse_bsl_path
    знает только категории из format_detector.METADATA_CATEGORIES (категории-хосты
    BSL-модулей), и не понимает чисто метаданные категории — EventSubscriptions,
    ScheduledJobs, FunctionalOptions, DefinedTypes и т.п. Для них fallback берёт
    первый сегмент пути и сверяет с _CATEGORY_RU (полный список indexable категорий).

    Layouts:
      EDT:           Category/<Name>/<Name>.mdo                — len>=3, name = parts[1]
      CF Ext:        Category/<Name>/Ext/...                   — len>=3, name = parts[1]
      CF sibling:    Category/<Name>.xml                       — len==2, name = stem
      Root file:     Configuration.xml / outside categories    — return (None, None)

    Возвращает (category, object_name) либо (category, None) для нераспознанного
    файла внутри категории, либо (None, None) для путей вне категорий.
    """
    info = parse_bsl_path(rel_path, base_path)
    if info.category and info.object_name:
        return (info.category, info.object_name)

    rel_parts = rel_path.replace("\\", "/").split("/")
    if not rel_parts:
        return (None, None)

    # parse_bsl_path может не знать категорию (отсутствует в METADATA_CATEGORIES) —
    # fallback на первый сегмент пути с проверкой по _CATEGORY_RU.
    category = info.category
    if not category and rel_parts[0] in _CATEGORY_RU:
        category = rel_parts[0]
    if not category:
        return (None, None)

    # CF sibling-only: Category/<Name>.xml (без объектного подкаталога).
    if len(rel_parts) == 2 and rel_parts[0] == category:
        filename = rel_parts[1]
        if filename.lower().endswith(".xml"):
            return (category, filename[: -len(".xml")])

    # EDT mdo / CF Ext / любой layout с объектным подкаталогом.
    if len(rel_parts) >= 3 and rel_parts[0] == category:
        return (category, rel_parts[1])

    return (category, None)


def _build_changed_objects(
    metadata_paths: set[str],
    base_path: str,
) -> tuple[dict[str, set[str]], set[str]]:
    """Resolve flat list of metadata paths into ``{category: {object_names}}``.

    Categories whose roots/unparseable paths cannot resolve to an object_name
    are returned in *unresolved* — those force the bulk fallback path.
    """
    changed: dict[str, set[str]] = {}
    unresolved: set[str] = set()
    for path in metadata_paths:
        category, object_name = _resolve_object_from_path(path, base_path)
        if category is None:
            continue
        if object_name is None:
            unresolved.add(category)
            continue
        changed.setdefault(category, set()).add(object_name)
    return changed, unresolved


def _get_optional_tables_state(conn: sqlite3.Connection) -> dict[str, bool]:
    """Single check of optional tables/features used by the pointwise dispatcher.

    Returns dict with: has_synonyms (feature flag), has_synonyms_table (physical
    table exists), has_metadata_references_table (physical table exists).
    """
    row = conn.execute("SELECT value FROM index_meta WHERE key='has_synonyms'").fetchone()
    if row is None:
        has_synonyms = True  # default for legacy
    else:
        try:
            value = row["value"]
        except (IndexError, KeyError):
            value = row[0]
        has_synonyms = str(value) == "1"
    existing = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('object_synonyms', 'metadata_references')"
        )
    }
    return {
        "has_synonyms": has_synonyms,
        "has_synonyms_table": "object_synonyms" in existing,
        "has_metadata_references_table": "metadata_references" in existing,
    }


def _category_object_count(conn: sqlite3.Connection, category: str) -> int:
    """Inventory size used by the soft (relative) threshold check.

    The source table depends on which table the category populates: Group A
    rows go into ``object_attributes``/``predefined_items`` (with category
    column), Group B rows go into dedicated single-table-per-category storage.
    """
    if category in {
        "Catalogs",
        "Documents",
        "InformationRegisters",
        "AccumulationRegisters",
        "AccountingRegisters",
    }:
        sql = "SELECT COUNT(DISTINCT object_name) FROM object_attributes WHERE category=?"
        params: tuple = (category,)
    elif category == "ChartsOfAccounts":
        sql = "SELECT COUNT(DISTINCT object_name) FROM predefined_items WHERE category=?"
        params = (category,)
    elif category == "EventSubscriptions":
        sql, params = "SELECT COUNT(*) FROM event_subscriptions", ()
    elif category == "ScheduledJobs":
        sql, params = "SELECT COUNT(*) FROM scheduled_jobs", ()
    elif category == "XDTOPackages":
        sql, params = "SELECT COUNT(*) FROM xdto_packages", ()
    else:
        return 0
    try:
        row = conn.execute(sql, params).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except sqlite3.OperationalError:
        return 0  # legacy index without the table → relative threshold off


def _can_use_pointwise(
    category: str,
    objects: set[str],
    unresolved: set[str],
    conn: sqlite3.Connection,
    telemetry: _PointwiseTelemetry,
) -> bool:
    """Decide pointwise vs bulk fallback for a single category."""
    if category not in _POINTWISE_ELIGIBLE_GROUP_A and category not in _POINTWISE_ELIGIBLE_GROUP_B:
        telemetry.note_fallback(category, "not_eligible")
        return False
    if category in unresolved:
        telemetry.note_fallback(category, "unresolved_root")
        return False
    if not objects:
        telemetry.note_fallback(category, "no_objects")
        return False
    total = _category_object_count(conn, category)
    if total and len(objects) >= _POINTWISE_MAX_RATIO * total:
        telemetry.note_fallback(category, "threshold_relative")
        return False
    if len(objects) >= _POINTWISE_MAX_OBJECTS:
        telemetry.note_fallback(category, "threshold_absolute")
        return False
    return True


# ---------------------------------------------------------------------------
# Якорь ссылок метаданных: номер строки САМОЙ ссылки (v1.33.0)
#
# Заменяет _line_for_ref / _line_for_ref_pointwise, которые искали <Name>X</Name>
# и отдавали ПЕРВОЕ вхождение имени по файлу: замер на боевых показал, что на
# 3000 ссылок attribute_type строка НИ РАЗУ не совпала со строкой тега типа,
# а 30% имён реквизитов встречаются в одном XML больше одного раза.
# ---------------------------------------------------------------------------
# v1.47.0: и реквизиты адресации задачи (`<AddressingAttribute>` CF, `<addressingAttributes>` EDT).
_SECTION_OPEN_RE = re.compile(
    r"<\s*(Attribute|Dimension|Resource|TabularSection|AddressingAttribute"
    r"|attributes|dimensions|resources|tabularSections|addressingAttributes)\b"
)
_TS_CLOSE_RE = re.compile(r"</\s*(?:TabularSection|tabularSections)\s*>")
_ANCHOR_NAME_RE = re.compile(r"<\s*[Nn]ame\s*>([^<]+)<\s*/\s*[Nn]ame\s*>")
_TYPE_BLOCK_OPEN_RE = re.compile(r"<\s*(?:Type|type|valueType)\s*>")
_TYPE_BLOCK_CLOSE_RE = re.compile(r"</\s*(?:Type|type|valueType)\s*>")
# Отдельный ТИП внутри блока: его текст нужен, чтобы сопоставить строку с ref_object.
# v1.47.0: и тип-набор <v8:TypeSet> — якорь ссылки из набора — строка самого токена, а не <Type>.
_TYPE_ITEM_RE = re.compile(r"<\s*(?:v8:Type|v8:TypeSet|types)\s*>([^<]+)<")
# ref_kind -> охватывающий тег (CF-вариант, EDT-вариант). Нужен, чтобы owner и
# based_on с ОДНИМ ref_object не схлопнулись в одну строку: такие пары есть в боевых
# конфигурациях, и порядок секций у CF и EDT противоположный.
_KIND_SECTION_TAGS: dict[str, tuple[str, ...]] = {
    "owner": ("Owners", "owners"),
    "based_on": ("BasedOn", "basedOn"),
}

# Виды, которым v1.33.0 заполняет `line`. Ровно те, что физически проходят через
# `_emit_refs` (единственный call-site — внутри цикла по `_ATTR_CATEGORIES`) и
# получают там `content_lines`. Всё остальное пишется своими коллекторами с жёстким
# `None` и остаётся NULL.
# ВАЖНО: `subsystem_content` в этот список НЕ входит. Подсистемы собирает отдельный
# цикл, который аппендит ссылку с `None` напрямую и `_emit_refs` не зовёт;
# Subsystems нет и в `_ATTR_CATEGORIES`.
# `characteristic_type` через `_emit_refs` проходит, но резолвится лишь частично
# (замер на боевых: заполнено 5 из 486), поэтому принудительно возвращается в None:
# «заполнено у одного процента» — контракт хуже честного NULL.
_ANCHORED_REF_KINDS: frozenset[str] = frozenset(
    {
        "attribute_type",
        "owner",
        "based_on",
        "default_object_form",
        "default_list_form",
    }
)

_TAG_VALUE_RE_CACHE: dict[str, re.Pattern] = {}


def _tag_value_re(value: str) -> re.Pattern:
    """Точное значение внутри тега: ``>Document.X<`` или ``="Document.X"``.

    Подстрочный поиск здесь запрещён: ``Document.Заказ`` нашёлся бы внутри
    ``Document.ЗаказКлиента`` и дал бы чужую строку.
    """
    pat = _TAG_VALUE_RE_CACHE.get(value)
    if pat is None:
        e = re.escape(value)
        pat = re.compile(rf">\s*{e}\s*<|=\s*\"{e}\"")
        _TAG_VALUE_RE_CACHE[value] = pat
    return pat


_ANCHOR_KIND_BY_TAG = {
    "attribute": "Attribute",
    "attributes": "Attribute",
    "dimension": "Dimension",
    "dimensions": "Dimension",
    "resource": "Resource",
    "resources": "Resource",
    "tabularsection": "TabularSection",
    "tabularsections": "TabularSection",
    # v1.47.0: без перевода тег дал бы None, и владелец ссылки не записался бы
    "addressingattribute": "AddressingAttribute",
    "addressingattributes": "AddressingAttribute",
}


class _RefAnchorIndex:
    """Строки ссылок метаданных: один проход по файлу, резолв ПО КЛЮЧУ ВЛАДЕЛЬЦА + ССЫЛКЕ.

    Почему не «монотонный курсор по файлу»: парсеры отдают ссылки НЕ в порядке
    документа (у регистров <Resource> в файле раньше <Dimension>, а эмитится позже;
    у документов <BasedOn> раньше <ChildObjects>, а эмитится позже), поэтому любой
    позиционный резолвер промахивается или откатывается к началу файла — то есть
    возвращает первое вхождение имени, а это ровно тот дефект, который тут чинится.

    Почему ключ включает ref_object, а не только имя владельца: составной тип даёт по
    ссылке на КАЖДЫЙ тип, и все они лежат на РАЗНЫХ строках внутри одного блока <Type>.
    Максимум на боевых — 266 типов у одного реквизита, растянутых на 266 строк:
    резолвер, отдающий всем строку контейнера <Type>, промахивается на сотни строк.

    ``line_for`` отдаёт строку КОНКРЕТНОГО типа, если ссылка сопоставлена; иначе строку
    открывающего <Type>; иначе строку объявления. ``None`` означает «якорь не найден»;
    подставлять произвольную строку запрещено.
    """

    _TYPE_LOOKAHEAD = 60

    def __init__(self, content_lines: list[str]) -> None:
        self._lines = content_lines
        # ключ владельца -> список экземпляров в порядке файла
        self._owners: dict[tuple[str, str, str], list[dict]] = {}
        # ключ владельца -> выбранный экземпляр (кеш: составной тип спрашивает многократно)
        self._picked: dict[tuple[str, str, str], dict | None] = {}
        self._plain: dict[tuple[str, str, str], int | None] = {}
        self._spans: dict[tuple[str, ...], list[tuple[int, int]]] = {}
        self._build()

    def _collect_types(self, start: int) -> tuple[int | None, dict[str, int]]:
        """От строки объявления найти блок типа и запомнить строку КАЖДОГО типа."""
        lines = self._lines
        block: int | None = None
        for j in range(start, min(start + self._TYPE_LOOKAHEAD, len(lines))):
            if _TYPE_BLOCK_OPEN_RE.search(lines[j]):
                block = j + 1
                break
            if _ANCHOR_NAME_RE.search(lines[j]):
                return None, {}  # начался следующий элемент — у этого типа нет
        if block is None:
            return None, {}
        by_ref: dict[str, int] = {}
        for j in range(block - 1, len(lines)):
            for m in _TYPE_ITEM_RE.finditer(lines[j]):
                canon = canonicalize_type_ref(m.group(1).strip())
                if canon and canon not in by_ref:
                    by_ref[canon] = j + 1
            if j > block - 1 and _TYPE_BLOCK_CLOSE_RE.search(lines[j]):
                break
        return block, by_ref

    def _build(self) -> None:
        cur_kind: str | None = None
        cur_ts = ""
        in_ts = False
        pending_ts_name = False
        lines = self._lines
        for idx, line in enumerate(lines):
            if _TS_CLOSE_RE.search(line):
                in_ts = False
                cur_ts = ""
                cur_kind = None
            for m in _SECTION_OPEN_RE.finditer(line):
                tag = _ANCHOR_KIND_BY_TAG.get(m.group(1).lower())
                if tag == "TabularSection":
                    in_ts = True
                    pending_ts_name = True
                    cur_kind = None
                else:
                    cur_kind = tag
            nm = _ANCHOR_NAME_RE.search(line)
            if nm is None:
                continue
            name = nm.group(1).strip()
            if pending_ts_name:
                cur_ts = name
                pending_ts_name = False
                continue
            if cur_kind is None:
                continue
            block, by_ref = self._collect_types(idx + 1)
            key = (cur_kind, cur_ts if in_ts else "", name)
            self._owners.setdefault(key, []).append({"decl": idx + 1, "block": block, "by_ref": by_ref})
            cur_kind = None  # один <Name> на секцию

    @staticmethod
    def _key(ref: dict) -> tuple[str, str, str] | None:
        suffix = ref.get("used_in_suffix", "") or ""
        if suffix.startswith(("Attribute.", "Dimension.", "Resource.", "AddressingAttribute.")):
            head, rest = suffix.split(".", 1)
            return head, "", rest.split(".", 1)[0]
        if suffix.startswith("TabularSection.") and ".Attribute." in suffix:
            ts = suffix.split("TabularSection.", 1)[1].split(".", 1)[0]
            name = suffix.split(".Attribute.", 1)[1].split(".", 1)[0]
            return "Attribute", ts, name
        return None

    def line_for(self, ref: dict) -> int | None:
        # Белый список видов — ЖЁСТКИЙ контракт, а не оптимизация (см. _ANCHORED_REF_KINDS).
        if ref.get("ref_kind", "") not in _ANCHORED_REF_KINDS:
            return None
        key = self._key(ref)
        if key is not None:
            # Экземпляр владельца выбирается ОДИН раз и кешируется: составной тип
            # спрашивает один и тот же ключ по разу на каждый тип (до 266 раз), и без
            # кеша владелец «исчерпался» бы после первого обращения. Следствие: если
            # один ключ (вид, табличная часть, имя) встречается в файле дважды — а в
            # валидных метаданных 1С имена внутри секции уникальны, — все ссылки уедут
            # в ПЕРВЫЙ экземпляр. На боевых конфигурациях такого входа не встретилось.
            if key not in self._picked:
                bucket = self._owners.get(key)
                self._picked[key] = bucket.pop(0) if bucket else None
            owner = self._picked[key]
            if owner is None:
                return None
            canon = (ref.get("ref_object") or "").strip()
            return owner["by_ref"].get(canon) or owner["block"] or owner["decl"]

        # Виды без имени реквизита в суффиксе: owner, based_on,
        # default_object_form, default_list_form.
        # Якорь — ТОЧНОЕ значение внутри тега; и значение, и область поиска зависят от ВИДА.
        kind = ref.get("ref_kind", "") or ""
        suffix = ref.get("used_in_suffix", "") or ""
        needle = self._plain_needle(ref)
        if not needle:
            return None
        # Кеш ключуется ТРОЙКОЙ (вид, ПОЛНЫЙ суффикс, значение). Ни вида, ни пары
        # (вид, значение) недостаточно: один объект бывает и владельцем, и основанием,
        # а полный суффикс несёт имя элемента и разводит одноимённые роли.
        ck = (kind, suffix, needle)
        if ck in self._plain:
            return self._plain[ck]
        found = self._search_tag_value(kind, needle)
        self._plain[ck] = found
        return found

    def _search_tag_value(self, kind: str, needle: str) -> int | None:
        """Линейный поиск точного значения тега в пределах секции вида.

        МИНА ДЛЯ ТОГО, КТО БУДЕТ РАСШИРЯТЬ ПОКРЫТИЕ. Это O(ссылок x строк).
        Здесь это дёшево ТОЛЬКО потому, что якорятся исключительно виды из
        ``_ANCHORED_REF_KINDS``: у них 2-3 ссылки на небольшой объектный XML.
        Замер на боевых: 3122 ссылки на 1255 файлах — 4.4 с, и это БЫСТРЕЕ
        одно-проходной карты (6.1 с): построить карту по каждому мелкому файлу
        дороже, чем трижды его просканировать.

        Как только сюда заведут ЛЮБОЙ объёмный вид (``role_rights``,
        ``subsystem_content``, ``exchange_plan_content``, ``defined_type_content``),
        линейный скан ОБЯЗАН быть заменён на одно-проходную карту
        «значение тега -> первая строка». Замер, показывающий цену ошибки: боевой
        файл прав на 1 162 203 строки и 105 282 ссылки — экстраполяция равномерной
        выборки даёт ~8700 с резолва на ОДИН файл против ~0.9 с с картой при
        идентичном результате.

        Порядок секций у CF и EDT РАЗНЫЙ (в CF Owners раньше BasedOn, в EDT наоборот),
        поэтому опираться на позицию нельзя — только на секцию.
        """
        pat = _tag_value_re(needle)
        found: int | None = None
        spans = self._kind_spans(kind)
        if spans:
            for a, b in spans:
                for i in range(a, b + 1):
                    if pat.search(self._lines[i]):
                        found = i + 1
                        break
                if found is not None:
                    break
        else:
            for i, line in enumerate(self._lines):
                if pat.search(line):
                    found = i + 1
                    break
        return found

    def _kind_spans(self, kind: str) -> list[tuple[int, int]]:
        """Границы секции, в которой обязана лежать ссылка данного вида (0-based, включая).

        Пустой список -> ограничения нет, ищем по всему файлу.
        """
        tags = _KIND_SECTION_TAGS.get(kind)
        if not tags:
            return []
        if tags in self._spans:
            return self._spans[tags]
        opens = [re.compile(rf"<\s*{t}\b") for t in tags]
        closes = [re.compile(rf"</\s*{t}\s*>") for t in tags]
        spans: list[tuple[int, int]] = []
        start: int | None = None
        for i, line in enumerate(self._lines):
            if start is None and any(o.search(line) for o in opens):
                start = i
                if any(c.search(line) for c in closes):
                    spans.append((start, i))
                    start = None
                continue
            if start is not None and any(c.search(line) for c in closes):
                spans.append((start, i))
                start = None
        self._spans[tags] = spans
        return spans

    @staticmethod
    def _plain_needle(ref: dict) -> str | None:
        """Что именно искать в файле для видов без имени реквизита.

        Для default_object_form / default_list_form ``ref_object`` — это САМ объект
        (self-reference), а путь формы лежит в ``used_in_suffix`` ПОСЛЕ ``=``: парсеры
        кладут туда ``DefaultObjectForm=Document.X.Form.ФормаДокумента``. Поиск по
        ``ref_object`` попадает в ``<Name>ИмяОбъекта</Name>`` в шапке файла — верных
        было бы НОЛЬ, а раньше там стоял честный NULL, то есть это был бы регресс.

        Ключа ``used_in`` в словаре ref НЕТ — он собирается в ``_emit_refs`` /
        ``_insert_references_for_object`` уже ПОСЛЕ вызова резолвера.
        """
        kind = ref.get("ref_kind", "") or ""
        suffix = ref.get("used_in_suffix", "") or ""
        if kind in ("default_object_form", "default_list_form"):
            return suffix.split("=", 1)[1].strip() if "=" in suffix else None
        return (ref.get("ref_object") or "").strip() or None


class _NullAnchorIndex:
    def line_for(self, ref: dict) -> int | None:  # noqa: ARG002
        return None


def _ref_anchor_index(content_lines: list[str] | None):
    """Фабрика: ``None`` на входе -> индекс, всегда отдающий ``None``."""
    if content_lines is None:
        return _NullAnchorIndex()
    return _RefAnchorIndex(content_lines)


def _insert_references_for_object(
    conn: sqlite3.Connection,
    source_category: str,
    source_object: str,
    parsed_refs: list[dict],
    rel_path: str,
    *,
    content_lines: list[str] | None = None,
) -> None:
    """Полный аналог локального _emit_refs из _collect_metadata_tables.

    Применяет _CATEGORY_TO_TYPE_PREFIX, пропускает refs без ref_object,
    собирает used_in (root + optional suffix), вычисляет line через
    _ref_anchor_index. Caller обязан проверить has_metadata_references_table.
    """
    if not parsed_refs:
        return
    type_prefix = _CATEGORY_TO_TYPE_PREFIX.get(source_category, source_category)
    used_in_root = f"{type_prefix}.{source_object}"
    # Один индекс якорей на файл — см. _emit_refs.
    anchor = _ref_anchor_index(content_lines)
    rows: list[tuple] = []
    for ref in parsed_refs:
        ref_object = ref.get("ref_object", "")
        if not ref_object:
            continue
        suffix = ref.get("used_in_suffix", "")
        used_in = f"{used_in_root}.{suffix}" if suffix else used_in_root
        line = anchor.line_for(ref)
        rows.append(
            (
                source_object,
                source_category,
                ref_object,
                ref.get("ref_kind", ""),
                used_in,
                rel_path,
                line,
            )
        )
    if rows:
        conn.executemany(
            "INSERT INTO metadata_references "
            "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _object_attribute_rows(object_name: str, category: str, parsed: dict, rel_path: str) -> list[tuple]:
    """Строки ``object_attributes`` одного описателя — общий построитель полной сборки и точечного обновления.

    ``(object_name, category, attr_name, attr_synonym, attr_type, attr_kind, ts_name, source_file)`` в порядке:
    реквизиты, измерения, ресурсы, колонки табличных частей, реквизиты адресации задачи (v1.47.0,
    ``attr_kind='addressing_attribute'``). Прежде — две копии одного кода (цикл сборки и точечный путь)."""
    rows: list[tuple] = []
    for section, kind in (("attributes", "attribute"), ("dimensions", "dimension"), ("resources", "resource")):
        for item in parsed.get(section, []):
            rows.append(
                (
                    object_name,
                    category,
                    item.get("name", ""),
                    item.get("synonym", ""),
                    normalize_type_string(item.get("type", "")),
                    kind,
                    None,
                    rel_path,
                )
            )
    for ts in parsed.get("tabular_sections", []):
        ts_name = ts.get("name", "")
        for ts_attr in ts.get("attributes", []):
            rows.append(
                (
                    object_name,
                    category,
                    ts_attr.get("name", ""),
                    ts_attr.get("synonym", ""),
                    normalize_type_string(ts_attr.get("type", "")),
                    "ts_attribute",
                    ts_name,
                    rel_path,
                )
            )
    for addr in parsed.get("addressing_attributes", []):
        rows.append(
            (
                object_name,
                category,
                addr.get("name", ""),
                addr.get("synonym", ""),
                normalize_type_string(addr.get("type", "")),
                "addressing_attribute",
                None,
                rel_path,
            )
        )
    return rows


def _insert_attributes_for_object(
    conn: sqlite3.Connection,
    category: str,
    object_name: str,
    parsed: dict,
    rel_path: str,
) -> None:
    rows = _object_attribute_rows(object_name, category, parsed, rel_path)
    if rows:
        conn.executemany(
            "INSERT INTO object_attributes "
            "(object_name, category, attr_name, attr_synonym, attr_type, "
            "attr_kind, ts_name, source_file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _find_predefined_file(base_path: str, category: str, object_name: str) -> Path | None:
    """Найти файл с предопределёнными элементами объекта (CF: Ext/Predefined.xml,
    EDT: <obj_dir>/<obj>.mdo)."""
    obj_dir = Path(base_path) / category / object_name
    cf = obj_dir / "Ext" / "Predefined.xml"
    if cf.is_file():
        return cf
    mdo = obj_dir / f"{object_name}.mdo"
    if mdo.is_file():
        return mdo
    return None


def _insert_predefined_for_object(
    conn: sqlite3.Connection,
    category: str,
    object_name: str,
    items: list[dict],
    rel_path: str,
) -> None:
    if not items:
        return
    rows: list[tuple] = []
    for item in items:
        types_json = json.dumps(item.get("types", []), ensure_ascii=False)
        rows.append(
            (
                object_name,
                category,
                item.get("name", ""),
                item.get("synonym", ""),
                item.get("code", ""),
                types_json,
                1 if item.get("is_folder") else 0,
                rel_path,
            )
        )
    if rows:
        conn.executemany(
            "INSERT INTO predefined_items "
            "(object_name, category, item_name, item_synonym, item_code, "
            "types_json, is_folder, source_file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _emit_predefined_refs(
    conn: sqlite3.Connection,
    category: str,
    object_name: str,
    items: list[dict],
    rel_path: str,
) -> None:
    """Refs из types предопределённых (ref_kind='predefined_characteristic_type')."""
    from rlm_tools_bsl.bsl_xml_parsers import canonicalize_type_ref

    if not items:
        return
    type_prefix = _CATEGORY_TO_TYPE_PREFIX.get(category, category)
    rows: list[tuple] = []
    for item in items:
        for type_str in item.get("types", []):
            canon = canonicalize_type_ref(type_str)
            if not canon:
                continue
            rows.append(
                (
                    object_name,
                    category,
                    canon,
                    "predefined_characteristic_type",
                    f"{type_prefix}.{object_name}.PredefinedItem.{item.get('name', '')}.Type",
                    rel_path,
                    None,
                )
            )
    if rows:
        conn.executemany(
            "INSERT INTO metadata_references "
            "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _command_entry_files(entry: Path) -> list[Path]:
    """Файл описания команды объекта — элемента ``<Объект>/Commands``: CF ``*.xml``, EDT ``<Имя>/<Имя>.command``
    (иначе ``.mdo``)."""
    if entry.is_file() and entry.suffix.lower() == ".xml":
        return [entry]
    if entry.is_dir():
        for cand in (entry / f"{entry.name}.command", entry / f"{entry.name}.mdo"):
            if cand.is_file():
                return [cand]
    return []


def _object_command_warm_paths(category: str, obj_dir: Path) -> list[str]:
    """Файлы, которые читает ``_object_command_ref_rows`` у объекта, в порядке чтения (прогрев раздела команд).
    Описатель владельца — первые варианты ``_find_metadata_xml`` по имени, без проверок существования: раздел идёт
    после цикла реквизитов, и прочитанный там описатель прогрев пропускает без обращения к диску (``_WarmSections``);
    отсутствующий вариант прогрев пропускает сам. Команды — одним листингом ``Commands`` (правило
    ``_command_entry_files``)."""
    root = os.fspath(obj_dir)
    if not os.path.isdir(root):
        return []
    name = os.path.basename(root)
    paths = [os.path.join(root, f"{name}.mdo"), f"{root}.xml"]
    try:
        with os.scandir(os.path.join(root, "Commands")) as it:
            entries = sorted(entry.name for entry in it)
    except OSError:
        return paths
    commands = os.path.join(root, "Commands")
    for entry_name in entries:
        paths.extend(os.fspath(p) for p in _command_entry_files(Path(commands, entry_name)))
    return paths


def _object_command_ref_rows(base: Path, category: str, obj_dir: Path) -> list[tuple]:
    """Строки ``command_parameter_type`` команд ОБЪЕКТА — общие для сборки и точечного обновления.

    v17: сначала описатель владельца ``<Имя>/<Имя>.mdo`` (EDT: команда объекта описана в нем, в
    ``Commands/<Имя>/`` лежит только модуль) — НЕЗАВИСИМО от наличия каталога ``Commands/``: команда
    может быть объявлена без выгруженного модуля. Затем прежний обход ``Commands/*`` для CF-дескрипторов
    (``*.xml``) и ``<Имя>/<Имя>.command|.mdo``; команда, уже описанная владельцем, второй строкой не
    дублируется.

    v1.47.0: описатель владельца — ``_find_metadata_xml`` (``.mdo`` EDT, иначе ``<Категория>/<Имя>.xml`` CF): у
    выгрузки Конфигуратора команда объекта тоже описана в описателе владельца (``<ChildObjects><Command>``)."""
    from rlm_tools_bsl.bsl_xml_parsers import parse_command_parameter_type, parse_object_commands_parameter_types

    obj_name = obj_dir.name
    type_prefix = _CATEGORY_TO_TYPE_PREFIX.get(category, category)
    rows: list[tuple] = []
    owner_cmds: set[str] = set()
    owner_descriptor = _find_metadata_xml(obj_dir, category)
    if owner_descriptor is not None:
        text = _read_text(owner_descriptor)
        if text:
            rel = owner_descriptor.relative_to(base).as_posix()
            for ref_dict in parse_object_commands_parameter_types(text):
                cmd_name = ref_dict["command_name"]
                owner_cmds.add(cmd_name.casefold())
                rows.append(
                    (
                        obj_name,
                        category,
                        ref_dict["ref_object"],
                        "command_parameter_type",
                        f"{type_prefix}.{obj_name}.Command.{cmd_name}.CommandParameterType",
                        rel,
                        None,
                    )
                )
    cmd_dir = obj_dir / "Commands"
    if not cmd_dir.is_dir():
        return rows
    for entry in sorted(cmd_dir.iterdir()):
        for cfp in _command_entry_files(entry):
            text = _read_text(cfp)
            if not text:
                continue
            parsed_cmds = parse_command_parameter_type(text)
            if not parsed_cmds:
                continue
            rel = cfp.relative_to(base).as_posix()
            for ref_dict in parsed_cmds:
                canon = ref_dict.get("ref_object", "")
                cmd_name = ref_dict.get("command_name", "") or entry.stem
                if not canon or cmd_name.casefold() in owner_cmds:
                    continue
                rows.append(
                    (
                        obj_name,
                        category,
                        canon,
                        "command_parameter_type",
                        f"{type_prefix}.{obj_name}.Command.{cmd_name}.CommandParameterType",
                        rel,
                        None,
                    )
                )
    return rows


def _emit_object_command_refs(
    conn: sqlite3.Connection,
    base_path: str,
    category: str,
    object_name: str,
) -> None:
    """Refs команд объекта (описатель владельца + ``Commands/*``) — ref_kind='command_parameter_type'."""
    obj_dir = Path(base_path) / category / object_name
    if not obj_dir.is_dir():
        return
    rows = _object_command_ref_rows(Path(base_path), category, obj_dir)
    if rows:
        conn.executemany(
            "INSERT INTO metadata_references "
            "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _insert_templates_for_object(
    conn: sqlite3.Connection,
    base_path: str,
    owner_ref: str,
    category: str,
    object_name: str,
    parsed: dict,
    rel_path: str,
) -> None:
    """Макеты ОДНОГО объекта на точечном пути — обе раскладки.

    CF: описатель лежит ОТДЕЛЬНЫМ файлом ``<Категория>/<Объект>/Templates/<Имя>.xml``,
    поэтому привязка к владельцу идёт ПО ПУТИ — иначе правка описателя обновила бы
    не ту строку или ни одной. EDT: блоки ``<templates>`` уже разобраны из ``.mdo``
    владельца, второго чтения нет.
    """
    from rlm_tools_bsl.bsl_xml_parsers import parse_template_descriptor

    rows: list[tuple] = []
    tmpl_dir = Path(base_path) / category / object_name / "Templates"
    if tmpl_dir.is_dir():
        for fp in sorted(tmpl_dir.iterdir()):
            if not fp.is_file() or fp.suffix.lower() != ".xml":
                continue
            text = _read_text(fp)
            if not text:
                continue
            parsed_tmpl = parse_template_descriptor(text)
            if not parsed_tmpl:
                continue
            rows.append(
                (
                    owner_ref,
                    parsed_tmpl["name"],
                    parsed_tmpl.get("synonym") or "",
                    parsed_tmpl.get("template_type") or "",
                    fp.relative_to(Path(base_path)).as_posix(),
                )
            )
    for tmpl in parsed.get("templates") or []:
        if not isinstance(tmpl, dict) or not tmpl.get("name"):
            continue
        # CF-ветка parse_metadata_xml отдаёт только имя (synonym/template_type —
        # None): полные строки уже собраны выше из описателей, поэтому пустышку
        # дублировать нельзя.
        if tmpl.get("template_type") is None:
            continue
        rows.append(
            (
                owner_ref,
                tmpl["name"],
                tmpl.get("synonym") or "",
                tmpl.get("template_type") or "",
                rel_path,
            )
        )
    if rows:
        try:
            conn.executemany(_V16_TABLE_INSERT_SQL["templates"], rows)
        except sqlite3.OperationalError:
            pass


def _insert_synonym_for_object(
    conn: sqlite3.Connection,
    category: str,
    object_name: str,
    parsed: dict,
    rel_path: str,
) -> None:
    if not parsed or parsed.get("error"):
        return
    # v1.47.0: объект без синонима — тоже строка, с пустым синонимом «<Категория>: » (как у сборщика,
    # `_collect_object_synonyms`); прежде такой объект строки не получал.
    prefix = _CATEGORY_RU.get(category, category)
    synonym = f"{prefix}: {parsed.get('synonym') or ''}"
    conn.execute(
        "INSERT INTO object_synonyms (object_name, category, synonym, file) VALUES (?, ?, ?, ?)",
        (object_name, category, synonym, rel_path),
    )


def _refresh_object(
    conn: sqlite3.Connection,
    base_path: str,
    category: str,
    object_name: str,
    opt: dict[str, bool],
) -> None:
    """Pointwise refresh — Group A category (Catalogs, Documents, registers, ChartsOfAccounts).

    Удаляет старые строки во всех таблицах объекта и вставляет новые из
    содержимого .mdo/.xml объекта. Если файл удалён — INSERT не выполняется.
    """
    from rlm_tools_bsl.bsl_xml_parsers import parse_metadata_xml, parse_predefined_items

    # 1. DELETE по таблицам объекта.
    conn.execute(
        "DELETE FROM object_attributes WHERE category=? AND object_name=?",
        (category, object_name),
    )
    conn.execute(
        "DELETE FROM predefined_items WHERE category=? AND object_name=?",
        (category, object_name),
    )
    if opt.get("has_metadata_references_table"):
        # v1.47.0: строки форм объекта (`_FORM_SOURCE_REF_KINDS`) обновляет шаг `form_elements`, не точечный путь.
        # v1.50.0 (П7): и строки запросов СКД его макетов (`_SEPARATE_STEP_REF_KINDS`) — шаг макетов.
        conn.execute(
            "DELETE FROM metadata_references WHERE source_category=? AND source_object=? "  # noqa: S608
            f"AND ref_kind NOT IN {_SEPARATE_STEP_REF_KINDS_SQL}",
            (category, object_name),
        )
    if opt.get("has_synonyms") and opt.get("has_synonyms_table"):
        conn.execute(
            "DELETE FROM object_synonyms WHERE category=? AND object_name=?",
            (category, object_name),
        )
    # v16: объявленный состав движений и макеты объекта. Точечный путь ОБЯЗАН
    # знать про них: `Documents` входит в whitelist Group A, и без DELETE+INSERT
    # здесь правка документа оставила бы обе таблицы протухшими, а `index info`
    # отрапортовал бы успех.
    _owner_ref_pw = _owner_ref_for(category, object_name)
    if category == "Documents":
        try:
            conn.execute("DELETE FROM declared_register_records WHERE document_ref=?", (_owner_ref_pw,))
        except sqlite3.OperationalError:
            pass
    try:
        conn.execute("DELETE FROM templates WHERE owner_ref=?", (_owner_ref_pw,))
    except sqlite3.OperationalError:
        pass

    # 2. Найти файл объекта (EDT, CF sibling, CF Ext) — _find_metadata_xml сам
    #    закрывает CF sibling-only через obj_dir.parent (Path.parent работает
    #    даже на несуществующих путях).
    obj_dir = Path(base_path) / category / object_name
    file_path = _find_metadata_xml(obj_dir, category)
    if file_path is None:
        return  # объект удалён — DELETE уже сделан, выходим.

    content = _read_text(file_path)
    if not content:
        raise PointwiseRefreshFailed(category, object_name, "empty content")
    try:
        parsed = parse_metadata_xml(content)
    except Exception as exc:  # noqa: BLE001 — diagnostic shim
        raise PointwiseRefreshFailed(category, object_name, f"parse error: {exc}") from exc
    if parsed is None:
        # parse_metadata_xml глотает ParseError в None (Finding #5); распознаём
        # битый XML отдельно от валидного-но-пустого, чтобы причина rollback не терялась.
        raise PointwiseRefreshFailed(category, object_name, "malformed metadata XML")
    if not parsed:
        raise PointwiseRefreshFailed(category, object_name, "parser returned empty")

    rel = file_path.relative_to(Path(base_path)).as_posix()

    # 4. Attributes (Group A subset с object_attributes).
    if category in _ATTR_CATEGORIES:
        _insert_attributes_for_object(conn, category, object_name, parsed, rel)

    # 5. Predefined — отдельный source_file для CF (Predefined.xml).
    if category in _PREDEFINED_CATEGORIES:
        predefined_file = _find_predefined_file(base_path, category, object_name)
        if predefined_file is not None:
            pred_content = _read_text(predefined_file)
            if pred_content:
                try:
                    items = parse_predefined_items(pred_content) or []
                except Exception:  # noqa: BLE001
                    items = []
                pred_rel = predefined_file.relative_to(Path(base_path)).as_posix()
                _insert_predefined_for_object(conn, category, object_name, items, pred_rel)
                if opt.get("has_metadata_references_table"):
                    _emit_predefined_refs(conn, category, object_name, items, pred_rel)

    # 6. Synonyms (gated by feature + table existence).
    if opt.get("has_synonyms") and opt.get("has_synonyms_table"):
        _insert_synonym_for_object(conn, category, object_name, parsed, rel)

    # 7-8. metadata_references — все DELETE/INSERT защищены has_metadata_references_table.
    if opt.get("has_metadata_references_table"):
        # Refs из parsed.references — bulk collector эмитит их ТОЛЬКО в loop по
        # _ATTR_CATEGORIES, поэтому pointwise обязан эмитить РОВНО тот же набор:
        # иначе точечный путь разошёлся бы со свежей полной сборкой.
        # v1.47.0: ChartsOfAccounts — в общем списке, его ссылки (реквизиты, `based_on`, связующие свойства)
        # идут этой веткой; прежняя ветка «только `based_on`» для `_BASED_ON_EXTRA_CATEGORIES` удалена.
        if category in _ATTR_CATEGORIES:
            _insert_references_for_object(
                conn,
                category,
                object_name,
                parsed.get("references", []),
                rel,
                content_lines=content.splitlines(),
            )
        if category in _CMD_HOST_CATS:
            _emit_object_command_refs(conn, base_path, category, object_name)

    # 9. v16 — объявленный состав движений и макеты объекта.
    if category == "Documents":
        declared_rows = [(_owner_ref_pw, reg_ref, rel) for reg_ref in parsed.get("register_records") or []]
        if declared_rows:
            try:
                conn.executemany(_V16_TABLE_INSERT_SQL["declared_register_records"], declared_rows)
            except sqlite3.OperationalError:
                pass
    _insert_templates_for_object(conn, base_path, _owner_ref_pw, category, object_name, parsed, rel)


# ---------------------------------------------------------------------------
# Pointwise — Group B (event_subscriptions / scheduled_jobs / xdto_packages)
# ---------------------------------------------------------------------------


def _find_global_metadata_file(base_path: str, category: str, object_name: str) -> Path | None:
    """EventSubscriptions / ScheduledJobs: EDT (<obj>/<obj>.mdo) или CF sibling
    (<Category>/<obj>.xml) или CF Ext fallback."""
    obj_dir = Path(base_path) / category / object_name
    return _find_metadata_xml(obj_dir, category)


def _escape_for_sql_like(s: str) -> str:
    """Escape SQL LIKE special chars (\\, %, _) using ``\\`` as ESCAPE char.

    Used by deletion path to safely build prefix-match LIKE patterns from
    user-provided category/object names without risking over-deletion when
    the name contains ``_`` (single-char wildcard) or ``%`` (multi-char wildcard).
    Backslashes are escaped FIRST so subsequent escape-prefixes are not double-escaped.
    """
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_contains(value: str) -> str:
    """Параметр подстрочного ``LIKE ? ESCAPE '\\'``: ``%`` и ``_`` значения — литералы.

    v1.40.0: канон подстрочного фильтра во всём ридере — ``py_lower(col) LIKE
    py_lower(?) ESCAPE '\\'`` с этим параметром. Живые ветки тех же хелперов ищут
    литерально (``name.lower() in …``), и без экранирования имя 1С с ``_``
    (префикс доработок ``тст_``, ``ПроизводственнаяОперация2_2``) давало на индексной ветке шаблон.
    """
    return "%" + _escape_for_sql_like(value) + "%"


# ---------------------------------------------------------------------------
# Bounded role detail (v1.34.0)
# ---------------------------------------------------------------------------
# `role_rights` на боевой конфигурации — сотни тысяч строк, поэтому детализация
# «какое право к какому объекту» обязана быть ОГРАНИЧЕННОЙ по построению, а не
# «обычно небольшой». Единица лимита — distinct-пара ``(object, right)``, а не
# только объект: иначе один объект с тысячами синтетических right names всё равно
# создал бы неограниченный вложенный список.
_ROLE_DETAILS_DEFAULT = 20
_ROLE_DETAILS_MAX = 100


def _normalize_role_details_limit(value) -> tuple[int, str | None]:
    """ТОТАЛЬНЫЙ нормализатор ``details_limit`` → ``(effective, warning|None)``.

    Отдельно от общего ``_coerce_bound``: тот допускает ``±inf`` до ``int(value)``
    и бросает ``OverflowError``. Здесь ``math.isfinite`` проверяется ТОЛЬКО для
    ``float`` и ДО ``int``, а произвольно большой ``int`` сравнивается/clamp-ится
    без float-конверсии. Числовая конвенция проекта сохранена: дробное усекается,
    negative/``bool``/нечисло/``NaN`` дают default; ``+inf`` — превышение (clamp к
    ``_ROLE_DETAILS_MAX``), ``-inf`` — нижняя ошибка (default).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return _ROLE_DETAILS_DEFAULT, (
            f"details_limit: недопустимое значение {value!r} — использую {_ROLE_DETAILS_DEFAULT}."
        )
    if isinstance(value, float):
        if value != value:  # NaN
            return _ROLE_DETAILS_DEFAULT, f"details_limit: NaN — использую {_ROLE_DETAILS_DEFAULT}."
        if value == float("inf"):
            return _ROLE_DETAILS_MAX, f"details_limit: +inf — ограничил до {_ROLE_DETAILS_MAX}."
        if value == float("-inf"):
            return _ROLE_DETAILS_DEFAULT, f"details_limit: -inf — использую {_ROLE_DETAILS_DEFAULT}."
        if value < 0:
            # Отрицательное судится ДО `int()` (v1.39.0): `int()` усекает К НУЛЮ,
            # поэтому `int(-0.5)` = 0, и проверка после усечения отрицательную
            # ДРОБЬ не видела вовсе — `-0.5` молча давал пустую детализацию вместо
            # дефолта, хотя докстринг выше обещает обратное. Та же правка сделана
            # в `_coerce_bound` и в его зеркале `Sandbox._note_saturation`.
            return _ROLE_DETAILS_DEFAULT, (
                f"details_limit: отрицательное {value!r} — использую {_ROLE_DETAILS_DEFAULT}."
            )
        value = int(value)
    if value < 0:
        return _ROLE_DETAILS_DEFAULT, (f"details_limit: отрицательное {value!r} — использую {_ROLE_DETAILS_DEFAULT}.")
    if value > _ROLE_DETAILS_MAX:
        return _ROLE_DETAILS_MAX, f"details_limit: {value} превышает потолок — ограничил до {_ROLE_DETAILS_MAX}."
    return int(value), None


class _RoleGroupBuilder:
    """Row-oriented группировка ролей с BOUNDED детализацией.

    Без ``primary_name`` (``get_roles_exact``, секция ``roles`` профиля) legacy-поля
    (``role_name``/``object``/``rights``/``file``), их значения и взаимный порядок прежние:
    ``object`` — первый объект потока, ``rights`` — ПОЛНЫЙ union прав роли. v1.49.0 (Д4, П4): с
    ``primary_name`` (``get_roles``/``find_roles``) ``object`` и ``rights`` — одна пара: ``object`` —
    точный объект запроса ``<Голова>.<primary_name>`` (два сегмента, без учёта регистра; при нескольких —
    с головой ``primary_head``, иначе первый по ``(object.casefold(), object)``), а точного среди
    совпадений роли нет — первый объект потока; ``rights`` — ПОЛНЫЕ права выбранного объекта в порядке
    первого появления (прежде — union прав всех совпадений). Additive-часть ограничена
    ``details_limit`` distinct-парами на роль, поэтому размер сериализованного
    результата равен ``O(roles * details_limit)``, а не ``O(role_rights)``.

    Для детерминированного top-k используется bounded accumulator, а не полный
    ``dict[object][right]``: точный счёт объектов/пар намеренно НЕ публикуется,
    чтобы не потребовать unbounded ``seen``-set.

    **v1.34.0 — accumulator ВЫТЕСНЯЮЩИЙ.** Удержание первых ``N`` пар делало бы
    sample зависимым от порядка строк SQLite: у обоих ролевых SQL нет
    ``ORDER BY``, поэтому две логически одинаковые базы, набранные в разном
    порядке вставки, отдавали бы РАЗНЫЕ ``matched_objects`` — сортировка в
    ``result()`` упорядочивает лишь уже удержанный префикс. Держим ``N``
    МИНИМАЛЬНЫХ пар по тому же ключу, которым результат и сортируется; порядок
    потока на выбор больше не влияет. ``ORDER BY`` в SQL для этого не годится:
    broad-маршрут стримит ~346K строк, и сортировка потребовала бы temp b-tree
    ровно там, где память и экономится. Вставка идёт в список ≤100 элементов,
    поэтому стоимость на строку остаётся постоянной.

    Legacy-поля ``object``/``file`` (query-or-first-match) от порядка потока
    зависели и раньше — их семантика намеренно НЕ трогается.

    **v1.51.0 — член запрошенного объекта (issue #45).** Член — объект прав из трёх и более сегментов
    ``<Голова>.<Имя>.…`` с ``<Имя>`` запроса (без учёта регистра) и головой ``primary_head`` (у голого имени — любой).
    Объект пары с ``primary_name``: точный с ``primary_head`` (у голого имени — первый точный по ключу), иначе первый
    член по ``(object.casefold(), object)``, иначе точный другой головы (омоним у ссылки), иначе первый объект потока.
    Ключ выборки и вытеснения — ``(ярус, object.casefold(), object, right.casefold(), right)``: ярус 0 — точный объект
    с ``primary_head`` (у голого имени — любой точный), 1 — члены, 2 — прочие; объект запроса и его члены идут первыми
    и чужими не вытесняются. Без ``primary_name`` ярус у всех пар 0 — порядок прежний. Кандидаты пары копятся у точных
    объектов, у первого объекта потока и у ОДНОГО члена — минимального по ключу (пришёл член меньше — права прежнего
    сбрасываются): память остаётся ``O(roles * details_limit)``.
    """

    __slots__ = ("_limit", "_order", "_groups", "_primary", "_primary_head")

    def __init__(self, details_limit: int, *, primary_name: str | None = None, primary_head: str | None = None):
        self._limit = max(0, int(details_limit))
        self._order: list[str] = []
        self._groups: dict[str, dict] = {}
        self._primary = primary_name.casefold() if primary_name else None
        self._primary_head = primary_head.casefold() if primary_head else None

    def _is_primary(self, object_name: str) -> bool:
        """Точный объект запроса: два сегмента ``<Голова>.<Имя>``, имя совпадает без учёта регистра."""
        head, dot, name = object_name.partition(".")
        return bool(head and dot and name) and "." not in name and name.casefold() == self._primary

    def _tier(self, object_name: str) -> int:
        """Ярус пары (v1.51.0): 0 — точный объект с ``primary_head`` (у голого имени — любой точный), 1 — член
        запрошенного объекта, 2 — прочее; без ``primary_name`` — 0 у всех (порядок прежний)."""
        if self._primary is None:
            return 0
        parts = object_name.split(".", 2)
        if len(parts) < 2 or not parts[0] or not parts[1] or parts[1].casefold() != self._primary:
            return 2
        if self._primary_head is not None and parts[0].casefold() != self._primary_head:
            return 2  # омоним другой головы и его члены — у ссылки чужие
        if len(parts) == 2:
            return 0
        return 1 if parts[2] else 2

    def add(self, role_name, object_name, right_name, file) -> None:
        slot = self._groups.get(role_name)
        if slot is None:
            slot = {
                "role_name": role_name,
                "object": object_name,
                "rights": [],
                "rights_set": set(),
                "file": file,
                # `pairs` — ОТСОРТИРОВАННЫЙ список sort-КЛЮЧЕЙ (ярус, object.casefold(),
                # object, right.casefold(), right), а не самих пар: по нему идёт и
                # вытеснение максимума, и итоговый порядок. `pairs_set` держит сами
                # пары и нужен только для дедупа входного потока. v1.51.0: ярус — `_tier`.
                "pairs": [],
                "pairs_set": set(),
                "truncated": False,
                # v1.49.0 (Д4): полные права кандидатов пары — точных объектов запроса и первого объекта потока
                # (упорядоченный набор прав: dict); без `primary_name` не копятся. v1.51.0: и ОДНОГО члена
                # запрошенного объекта — минимального по `(object.casefold(), object)` (`member`).
                "candidates": {},
                "member": None,
            }
            self._groups[role_name] = slot
            self._order.append(role_name)
        if right_name not in slot["rights_set"]:
            slot["rights_set"].add(right_name)
            slot["rights"].append(right_name)
        tier = self._tier(object_name)
        if self._primary is not None:
            candidates = slot["candidates"]
            if object_name == slot["object"] or self._is_primary(object_name):
                candidates.setdefault(object_name, {})[right_name] = None
            if tier == 1:
                member = slot["member"]
                if member is None or (object_name.casefold(), object_name) < (member.casefold(), member):
                    # Член меньше прежнего: права прежнего не нужны (если он не первый объект потока) — прежний
                    # больше не станет минимальным, а этот встречен впервые (иначе был бы минимальным раньше).
                    if member is not None and member != slot["object"]:
                        candidates.pop(member, None)
                    slot["member"] = member = object_name
                if object_name == member:
                    candidates.setdefault(object_name, {})[right_name] = None
        pair = (object_name, right_name)
        if pair in slot["pairs_set"]:
            return
        if self._limit <= 0:
            slot["truncated"] = True
            return
        key = (tier, object_name.casefold(), object_name, right_name.casefold(), right_name)
        if len(slot["pairs"]) >= self._limit:
            # Ещё одна distinct-пара за границей sample — флаг усечения поднят
            # в любом случае; вопрос лишь, ВЫТЕСНИТ ли она текущий максимум.
            slot["truncated"] = True
            if key >= slot["pairs"][-1]:
                return
            dropped = slot["pairs"].pop()
            slot["pairs_set"].discard((dropped[2], dropped[4]))
        slot["pairs_set"].add(pair)
        insort(slot["pairs"], key)

    def is_empty(self) -> bool:
        return not self._groups

    def result(self) -> list[dict]:
        out: list[dict] = []
        for role_name in self._order:  # порядок ПЕРВОГО появления роли — как раньше
            slot = self._groups[role_name]
            # Ключи накоплены УЖЕ отсортированными по (ярус, object.casefold(), object,
            # right.casefold(), right) — тем же порядком, которым выбирался top-k.
            pairs = [(k[2], k[4]) for k in slot["pairs"]]
            by_object: dict[str, list[str]] = {}
            for obj, right in pairs:
                by_object.setdefault(obj, []).append(right)
            obj_out, rights_out = slot["object"], slot["rights"]
            if self._primary is not None:
                obj_out = self._pick_primary(slot)
                rights_out = list(slot["candidates"].get(obj_out, {}))
            out.append(
                {
                    "role_name": slot["role_name"],
                    "object": obj_out,
                    "rights": rights_out,
                    "file": slot["file"],
                    "matched_objects": list(by_object.keys()),
                    "rights_by_object": [{"object": obj, "rights": rights} for obj, rights in by_object.items()],
                    "details_truncated": bool(slot["truncated"]),
                }
            )
        return out

    def _pick_primary(self, slot: dict) -> str:
        """Объект пары роли (v1.49.0, Д4; v1.51.0): (1) точный объект запроса с головой ``primary_head`` (у голого
        имени — первый точный по ``(object.casefold(), object)``); (2) первый член запрошенного объекта; (3) точный
        объект другой головы (омоним у ссылки); (4) первый объект потока."""
        exact = sorted((o for o in slot["candidates"] if self._is_primary(o)), key=lambda o: (o.casefold(), o))
        if self._primary_head is not None:
            for obj in exact:
                if obj.partition(".")[0].casefold() == self._primary_head:
                    return obj
        elif exact:
            return exact[0]
        if slot["member"] is not None:
            return slot["member"]
        return exact[0] if exact else slot["object"]


def _insert_global_object(
    conn: sqlite3.Connection,
    category: str,
    parsed: dict,
    rel_path: str,
) -> None:
    if category == "EventSubscriptions":
        handler = parsed.get("handler") or ""
        parts = handler.rsplit(".", 1)
        handler_module = parts[0].replace("CommonModule.", "") if len(parts) > 1 else ""
        handler_procedure = parts[-1] if parts else ""
        source_types = parsed.get("source_types") or []
        source_type_sets = parsed.get("source_type_sets") or []
        conn.execute(
            "INSERT INTO event_subscriptions "
            "(name, synonym, event, handler_module, handler_procedure, "
            "source_types, source_count, file, source_type_sets) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                parsed.get("name") or "",
                parsed.get("synonym") or "",
                parsed.get("event") or "",
                handler_module,
                handler_procedure,
                json.dumps(source_types, ensure_ascii=False),
                len(source_types),
                rel_path,
                json.dumps(source_type_sets, ensure_ascii=False),
            ),
        )
    elif category == "ScheduledJobs":
        method_name = parsed.get("method_name") or ""
        parts = method_name.rsplit(".", 1)
        handler_module = parts[0].replace("CommonModule.", "") if len(parts) > 1 else ""
        handler_procedure = parts[-1] if parts else ""
        restart = parsed.get("restart_on_failure") or {}
        conn.execute(
            "INSERT INTO scheduled_jobs "
            "(name, synonym, method_name, handler_module, handler_procedure, "
            "use, predefined, restart_count, restart_interval, file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                parsed.get("name") or "",
                parsed.get("synonym") or "",
                method_name,
                handler_module,
                handler_procedure,
                1 if parsed.get("use", True) else 0,
                1 if parsed.get("predefined", False) else 0,
                restart.get("count", 0),
                restart.get("interval", 0),
                rel_path,
            ),
        )


def _insert_xdto_package(
    conn: sqlite3.Connection,
    parsed: dict,
    rel_path: str,
) -> None:
    conn.execute(
        "INSERT INTO xdto_packages (name, namespace, types_json, file) VALUES (?, ?, ?, ?)",
        (
            parsed.get("name") or "",
            parsed.get("namespace") or "",
            json.dumps(parsed.get("types", []), ensure_ascii=False),
            rel_path,
        ),
    )


def _event_subscription_source_rows(parsed: dict, rel_path: str) -> list[tuple]:
    """Строки ``event_subscription_source`` подписки — общие для сборки и точечного пути Group B.

    Перечень типов (``source_types``) — строка на тип. v1.47.0: и набор ``DefinedType.X`` из ``source_type_sets`` —
    определяемый тип сам объект метаданных, и прежде ``find_references_to_object('ОпределяемыйТип.X')`` подписку на
    него не называл. Бесточечные платформенные наборы (``DocumentObject``) строк не дают: их члены раскрываются на
    чтении (``SourceTypeSet``), и это не меняется."""
    from rlm_tools_bsl.bsl_xml_parsers import canonicalize_type_ref

    name = parsed.get("name") or ""
    if not name:
        return []
    tokens = list(parsed.get("source_types") or [])
    tokens += [t for t in parsed.get("source_type_sets") or [] if t.split(".", 1)[0].casefold() == "definedtype"]
    rows: list[tuple] = []
    for st in tokens:
        canon = canonicalize_type_ref(st)
        if canon:
            rows.append(
                (
                    name,
                    "EventSubscriptions",
                    canon,
                    "event_subscription_source",
                    f"EventSubscription.{name}.Source",
                    rel_path,
                    None,
                )
            )
    return rows


def _emit_event_subscription_source_refs(
    conn: sqlite3.Connection,
    parsed: dict,
    rel_path: str,
) -> None:
    """Refs подписки (`_event_subscription_source_rows`) — ref_kind='event_subscription_source'."""
    rows = _event_subscription_source_rows(parsed, rel_path)
    if rows:
        conn.executemany(
            "INSERT INTO metadata_references "
            "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _refresh_xdto_package(
    conn: sqlite3.Connection,
    base_path: str,
    object_name: str,
    opt: dict[str, bool],
) -> None:
    """Pointwise refresh для XDTOPackages: EDT (<obj>/<obj>.mdo + Package.xdto) или
    CF sibling (XDTOPackages/<obj>.xml; Package.bin рядом игнорируется)."""
    from rlm_tools_bsl.bsl_xml_parsers import parse_metadata_xml, parse_xdto_package_xml

    pkg_dir = Path(base_path) / "XDTOPackages" / object_name
    mdo = pkg_dir / f"{object_name}.mdo"
    if mdo.is_file():
        main_path: Path | None = mdo
    else:
        sibling = Path(base_path) / "XDTOPackages" / f"{object_name}.xml"
        main_path = sibling if sibling.is_file() else None

    # object_synonyms cleanup — всегда (bulk path делает category-wide DELETE,
    # pointwise — точечно по (category, object_name)).
    if opt.get("has_synonyms") and opt.get("has_synonyms_table"):
        conn.execute(
            "DELETE FROM object_synonyms WHERE category=? AND object_name=?",
            ("XDTOPackages", object_name),
        )

    if main_path is None:
        # Удаление: row.name могло быть != object_name (внутренний <Name> в XML),
        # а row.file — любым из layouts, поддерживаемых _find_metadata_xml + bulk
        # rglob: EDT <obj>/<obj>.mdo, CF sibling <obj>.xml, CF Ext <obj>/Ext/*.xml.
        # Чистим по name + точным sibling-кандидатам + LIKE-prefix для всего,
        # что лежит под <Category>/<object_name>/ (ловит произвольный CF Ext layout).
        candidate_files = [
            f"XDTOPackages/{object_name}/{object_name}.mdo",
            f"XDTOPackages/{object_name}.xml",
        ]
        placeholders = ",".join("?" * len(candidate_files))
        like_prefix = _escape_for_sql_like(f"XDTOPackages/{object_name}/") + "%"
        conn.execute(
            f"DELETE FROM xdto_packages WHERE name=? OR file IN ({placeholders}) "  # noqa: S608
            f"OR file LIKE ? ESCAPE '\\'",
            (object_name, *candidate_files, like_prefix),
        )
        if opt.get("has_metadata_references_table"):
            conn.execute(
                f"DELETE FROM metadata_references "  # noqa: S608
                f"WHERE source_category=? AND (source_object=? "
                f"OR path IN ({placeholders}) OR path LIKE ? ESCAPE '\\')",
                ("XDTOPackages", object_name, *candidate_files, like_prefix),
            )
        return

    main_content = _read_text(main_path)
    if not main_content:
        raise PointwiseRefreshFailed("XDTOPackages", object_name, "empty main content")

    xdto_path = pkg_dir / "Package.xdto"
    xdto_content = _read_text(xdto_path) if xdto_path.is_file() else ""
    if xdto_content is None:
        xdto_content = ""

    try:
        parsed = parse_xdto_package_xml(main_content, xdto_content)
    except Exception as exc:  # noqa: BLE001
        raise PointwiseRefreshFailed("XDTOPackages", object_name, f"parse error: {exc}") from exc
    if not parsed:
        raise PointwiseRefreshFailed("XDTOPackages", object_name, "parser returned empty")

    rel = main_path.relative_to(Path(base_path)).as_posix()
    parsed_name = parsed.get("name") or object_name
    conn.execute(
        "DELETE FROM xdto_packages WHERE name=? OR file=?",
        (parsed_name, rel),
    )
    if opt.get("has_metadata_references_table"):
        conn.execute(
            "DELETE FROM metadata_references WHERE source_category=? AND (source_object=? OR path=?)",
            ("XDTOPackages", parsed_name, rel),
        )
    _insert_xdto_package(conn, parsed, rel)
    if opt.get("has_metadata_references_table"):
        _insert_references_for_object(
            conn,
            "XDTOPackages",
            parsed_name,
            parsed.get("references", []) or [],
            rel,
        )

    # object_synonyms — паритет с bulk (`_collect_object_synonyms` использует
    # parse_metadata_xml, не parse_xdto_package_xml). Лишний разовый парсинг
    # одного файла гарантирует совпадение Tier 5.
    if opt.get("has_synonyms") and opt.get("has_synonyms_table"):
        meta_parsed = parse_metadata_xml(main_content)
        if meta_parsed is None:
            # Finding #5: ParseError → None. Ветка недостижима (тот же main_content уже
            # успешно ET-распарсен parse_xdto_package_xml выше), debug-лог для hardening.
            logger.debug("_refresh_xdto_package: parse_metadata_xml returned None for %s", rel)
            meta_parsed = {}
        _insert_synonym_for_object(conn, "XDTOPackages", object_name, meta_parsed, rel)


def _refresh_global_object(
    conn: sqlite3.Connection,
    base_path: str,
    category: str,
    object_name: str,
    opt: dict[str, bool],
) -> None:
    """Pointwise refresh — Group B (один объект / одна целевая таблица)."""
    if category == "XDTOPackages":
        _refresh_xdto_package(conn, base_path, object_name, opt)
        return

    from rlm_tools_bsl.bsl_xml_parsers import (
        parse_event_subscription_xml,
        parse_metadata_xml,
        parse_scheduled_job_xml,
    )

    table = _GLOBAL_TABLE_BY_CATEGORY[category]
    parser = parse_event_subscription_xml if category == "EventSubscriptions" else parse_scheduled_job_xml

    # object_synonyms cleanup — всегда (Group B входит в _SYNONYM_CATEGORIES через
    # _CATEGORY_RU; bulk path делает category-wide DELETE, pointwise — точечно).
    if opt.get("has_synonyms") and opt.get("has_synonyms_table"):
        conn.execute(
            "DELETE FROM object_synonyms WHERE category=? AND object_name=?",
            (category, object_name),
        )

    file_path = _find_global_metadata_file(base_path, category, object_name)
    if file_path is None:
        # Удаление: parsed недоступен, чистим по object_name И по возможным
        # file-путям. row.name мог быть != object_name (внутренний <Name> в
        # XML), а row.file — любой из layouts: EDT <obj>/<obj>.mdo, CF sibling
        # <obj>.xml, CF Ext <obj>/Ext/*.xml (bulk-collector через rglob их
        # поддерживает все). Чистим по name + точным sibling-кандидатам + LIKE
        # prefix для всего, что лежит под <Category>/<object_name>/.
        candidate_files = [
            f"{category}/{object_name}/{object_name}.mdo",  # EDT
            f"{category}/{object_name}.xml",  # CF sibling
        ]
        placeholders = ",".join("?" * len(candidate_files))
        like_prefix = _escape_for_sql_like(f"{category}/{object_name}/") + "%"
        conn.execute(
            f"DELETE FROM {table} WHERE name=? OR file IN ({placeholders}) "  # noqa: S608
            f"OR file LIKE ? ESCAPE '\\'",
            (object_name, *candidate_files, like_prefix),
        )
        if opt.get("has_metadata_references_table"):
            conn.execute(
                f"DELETE FROM metadata_references "  # noqa: S608
                f"WHERE source_category=? AND (source_object=? "
                f"OR path IN ({placeholders}) OR path LIKE ? ESCAPE '\\')",
                (category, object_name, *candidate_files, like_prefix),
            )
        return

    content = _read_text(file_path)
    if not content:
        raise PointwiseRefreshFailed(category, object_name, "empty content")
    try:
        parsed = parser(content)
    except Exception as exc:  # noqa: BLE001
        raise PointwiseRefreshFailed(category, object_name, f"parse error: {exc}") from exc
    if not parsed:
        raise PointwiseRefreshFailed(category, object_name, "parser returned empty")

    rel = file_path.relative_to(Path(base_path)).as_posix()
    parsed_name = parsed.get("name") or object_name
    # full collector хранит row.name из parsed XML — поэтому DELETE/INSERT
    # идёт по parsed_name; дополнительно чистим по file/path, чтобы переименование
    # внутреннего <Name> в том же файле не оставило stale row.
    conn.execute(
        f"DELETE FROM {table} WHERE name=? OR file=?",  # noqa: S608
        (parsed_name, rel),
    )
    if opt.get("has_metadata_references_table"):
        conn.execute(
            "DELETE FROM metadata_references WHERE source_category=? AND (source_object=? OR path=?)",
            (category, parsed_name, rel),
        )

    _insert_global_object(conn, category, parsed, rel)

    if opt.get("has_metadata_references_table"):
        _insert_references_for_object(
            conn,
            category,
            parsed_name,
            parsed.get("references", []) or [],
            rel,
        )
        if category == "EventSubscriptions":
            _emit_event_subscription_source_refs(conn, parsed, rel)

    # object_synonyms — паритет с bulk: `_collect_object_synonyms` использует
    # `parse_metadata_xml`, не специализированный парсер. Лишний один парсинг
    # на объект гарантирует совпадение синонима с bulk path.
    if opt.get("has_synonyms") and opt.get("has_synonyms_table"):
        try:
            meta_parsed = parse_metadata_xml(content)
        except Exception as exc:
            logger.warning(
                "pointwise synonym refresh: skipping %s/%s due to parse error: %s",
                category,
                object_name,
                exc,
            )
            meta_parsed = {}
        else:
            if meta_parsed is None:
                # ParseError проглочена в None (Finding #5) — сохраняем warning
                logger.warning(
                    "pointwise synonym refresh: skipping %s/%s — malformed metadata XML",
                    category,
                    object_name,
                )
                meta_parsed = {}
        if meta_parsed:
            _insert_synonym_for_object(conn, category, object_name, meta_parsed, rel)


# ---------------------------------------------------------------------------
# File paths collection for navigation index
# ---------------------------------------------------------------------------
_FILE_NAV_EXTENSIONS = {".bsl", ".mdo", ".xml"}

# Directories to skip (same as helpers._SKIP_DIRS)
_SKIP_DIRS_NAV = {
    ".git",
    ".build",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".tox",
    ".mypy_cache",
    ".cache",
    ".rlm_cache",
}


def _collect_file_paths(base_path: str) -> list[tuple]:
    """Collect all .bsl/.mdo/.xml file paths for the navigation index.

    Returns list of tuples ready for INSERT:
        (rel_path, extension, dir_path, filename, depth, size, mtime)

    v1.47.0: обход — тот же, что у прежнего ``os.walk`` (сверху вниз, подкаталоги в порядке листинга, в ссылки на
    каталоги не заходит, каталог, листинг которого оборвался ошибкой, пропускается целиком), но размер и время файла
    берутся из записи каталога (``DirEntry.stat()``): на Windows — без отдельного открытия каждого файла (на крупной
    ERP-конфигурации ~23 с → ~6 с). Состав и порядок строк прежние.
    """
    rows: list[tuple] = []
    stack: list[tuple[str, str]] = [(os.fspath(Path(base_path)), "")]
    while stack:
        top, rel_dir = stack.pop()
        subdirs: list[tuple[str, str]] = []
        files: list[os.DirEntry] = []
        try:
            with os.scandir(top) as it:
                for entry in it:
                    try:
                        is_dir = entry.is_dir()
                    except OSError:
                        is_dir = False
                    if not is_dir:
                        files.append(entry)
                        continue
                    name = entry.name
                    if name in _SKIP_DIRS_NAV or name.startswith("."):
                        continue
                    try:
                        is_link = entry.is_symlink()
                    except OSError:  # как `os.path.islink` у `os.walk`: ошибка — не ссылка
                        is_link = False
                    if not is_link:
                        subdirs.append((entry.path, f"{rel_dir}/{name}" if rel_dir else name))
        except OSError:
            continue
        for entry in files:
            fname = entry.name
            if fname.startswith("."):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext not in _FILE_NAV_EXTENSIONS:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            rows.append((rel, ext, rel_dir, fname, rel.count("/") + 1, st.st_size, st.st_mtime))
        stack.extend(reversed(subdirs))

    return rows


def _insert_file_paths(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """Insert file navigation paths into the database."""
    try:
        conn.execute("DELETE FROM file_paths")
    except sqlite3.OperationalError:
        pass
    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO file_paths "
            "(rel_path, extension, dir_path, filename, depth, size, mtime) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def _apply_file_paths(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """Свежий навигационный обход — разностью со строками таблицы (v1.48.0): удаляются исчезнувшие и изменившиеся
    строки, вставляются новые и изменившиеся. Итог — тот же, что ``_insert_file_paths`` (DELETE всех и вставка; при
    повторе пути побеждает последняя строка, как у ``INSERT OR REPLACE``)."""
    try:
        existing = {
            r[0]: tuple(r[1:])
            for r in conn.execute("SELECT rel_path, extension, dir_path, filename, depth, size, mtime FROM file_paths")
        }
    except sqlite3.OperationalError:
        _insert_file_paths(conn, rows)
        return
    fresh: dict[str, tuple] = {}
    for row in rows:
        fresh[row[0]] = row
    stale = [rel for rel, values in existing.items() if rel not in fresh or tuple(fresh[rel][1:]) != values]
    added = [row for rel, row in fresh.items() if existing.get(rel) != tuple(row[1:])]
    for chunk in _chunked(stale):
        conn.execute(f"DELETE FROM file_paths WHERE rel_path IN ({','.join('?' * len(chunk))})", chunk)  # noqa: S608
    if added:
        conn.executemany(
            "INSERT OR REPLACE INTO file_paths "
            "(rel_path, extension, dir_path, filename, depth, size, mtime) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            added,
        )


# ---------------------------------------------------------------------------
# Regex for register movements (in-band extraction from Document BSL)
# ---------------------------------------------------------------------------
# Capture the register name after ``Движения.`` but reject BSL method-calls on the
# recordset-manager itself (``Движения.Записать()`` — commit-all method; likewise
# .Очистить()/.Прочитать()/…). The negative lookahead ``(?!\w+\s*\()`` is placed
# BEFORE the capture on purpose: after a greedy ``(\w+)`` it would backtrack to
# ``Записат`` (dropping the trailing ``ь``) and slip a truncated artefact through.
# Placed first, it rejects the whole ``<ident>(`` position; a real register
# (``Движения.Рег.`` / ``Движения.Рег[…]``) is never immediately followed by ``(``.
_MOVEMENTS_RE = re.compile(r"\u0414\u0432\u0438\u0436\u0435\u043d\u0438\u044f\.(?!\w+\s*\()(\w+)")  # Движения.RegName
# Unambiguous collection-methods of the ``Движения`` recordset manager. Used as a
# read-time stop-set to clean pre-existing indexes (rows built before the lookahead
# fix) AND as belt-and-suspenders on build/live. Conservative on purpose (Codex #3):
# ambiguous names that could be a real register (Количество/Получить/Найти/Добавить/
# Отбор/…) are deliberately excluded — the lookahead already drops their call form.
_MOVEMENT_METHOD_NOISE = frozenset(
    {
        "записать",
        "прочитать",
        "читать",
        "очистить",
        "записывать",
        "выгрузить",
        "загрузить",
        "модифицированность",
        "обойти",
    }
)
_ERP_MECHANISM_RE = re.compile(
    r"\u041c\u0435\u0445\u0430\u043d\u0438\u0437\u043c\u044b\u0414\u043e\u043a\u0443\u043c\u0435\u043d\u0442\u0430"
    r'\.\u0414\u043e\u0431\u0430\u0432\u0438\u0442\u044c\(\s*"(\w+)"'
)  # МеханизмыДокумента.Добавить("RegName")
_MANAGER_TABLE_RE = re.compile(
    r"(?:\u0424\u0443\u043d\u043a\u0446\u0438\u044f|\u041f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u0430)\s+"
    r"\u0422\u0435\u043a\u0441\u0442\u0417\u0430\u043f\u0440\u043e\u0441\u0430"
    r"\u0422\u0430\u0431\u043b\u0438\u0446\u0430(\w+)\s*\(",
    re.IGNORECASE,
)  # Функция|Процедура ТекстЗапросаТаблицаRegName(
_ADAPTED_PROC_RE = re.compile(
    r"(?:\u0424\u0443\u043d\u043a\u0446\u0438\u044f|\u041f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u0430)\s+"
    r"\u0410\u0434\u0430\u043f\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u044b\u0439"
    r"\u0422\u0435\u043a\u0441\u0442\u0417\u0430\u043f\u0440\u043e\u0441\u0430"
    r"\u0414\u0432\u0438\u0436\u0435\u043d\u0438\u0439\u041f\u043e\u0420\u0435\u0433\u0438\u0441\u0442\u0440\u0443\b.*?\n"
    r"(.*?)"
    r"\n\s*\u041a\u043e\u043d\u0435\u0446(?:\u0424\u0443\u043d\u043a\u0446\u0438\u0438|\u041f\u0440\u043e\u0446\u0435\u0434\u0443\u0440\u044b)",
    re.IGNORECASE | re.DOTALL,
)  # Функция|Процедура АдаптированныйТекстЗапросаДвиженийПоРегистру...КонецФункции|КонецПроцедуры
_ADAPTED_REG_RE = re.compile(
    r'\u0418\u043c\u044f\u0420\u0435\u0433\u0438\u0441\u0442\u0440\u0430\s*=\s*"(\w+)"',
    re.IGNORECASE,
)  # ИмяРегистра = "RegName"


# Прямое создание набора записей из ManagerModule:
#   РегистрыСведений.X.СоздатьНаборЗаписей()  |  InformationRegisters.X.CreateRecordSet()
# Наивное расширение `Движения.X` на менеджер давало 31-34% ложных срабатываний
# (Движения.Количество / .Отбор / .Колонки — поля набора, а не имена регистров),
# поэтому берётся только эта однозначная форма, и имя дополнительно
# валидируется по каталогу регистров при вставке.
_MANAGER_RECORDSET_RE = re.compile(
    r"(?<![\w.])(?:\u0420\u0435\u0433\u0438\u0441\u0442\u0440\u044b(?:\u0421\u0432\u0435\u0434\u0435\u043d\u0438\u0439|\u041d\u0430\u043a\u043e\u043f\u043b\u0435\u043d\u0438\u044f|\u0411\u0443\u0445\u0433\u0430\u043b\u0442\u0435\u0440\u0438\u0438|\u0420\u0430\u0441\u0447\u0435\u0442\u0430)"
    r"|(?:Information|Accumulation|Accounting|Calculation)Registers)"
    r"\s*\.\s*(\w+)\s*\.\s*(?:\u0421\u043e\u0437\u0434\u0430\u0442\u044c\u041d\u0430\u0431\u043e\u0440\u0417\u0430\u043f\u0438\u0441\u0435\u0439|CreateRecordSet)\s*\(",
    re.IGNORECASE,
)  # РегистрыСведений.X.СоздатьНаборЗаписей( | InformationRegisters.X.CreateRecordSet(

# ИНДЕКСАТОРНАЯ форма обращения к менеджеру регистров:
#   РегистрыНакопления[МетаданныеРегистра.Имя].СоздатьНаборЗаписей()
#   РегистрыСведений["ИмяРегистра"].СоздатьНаборЗаписей()
#
# Существующая `_MANAGER_RECORDSET_RE` дать её НЕ МОЖЕТ: она требует литеральное
# имя между двумя точками, то есть КАЖДОЕ её совпадение статично по построению,
# и «совпадение, имя которого не литерал» там недостижимо.
#
# Набор методов тот же, что у первой (СоздатьНаборЗаписей / CreateRecordSet):
# `СоздатьМенеджерЗаписи` движением НАБОРА не является, а без метода
# (`МенеджерРегистра = РегистрыНакопления[ИмяРегистра];`) движения нет вовсе.
_MANAGER_INDEXER_RE = re.compile(
    r"(?<![\w.])(?:\u0420\u0435\u0433\u0438\u0441\u0442\u0440\u044b(?:\u0421\u0432\u0435\u0434\u0435\u043d\u0438\u0439|\u041d\u0430\u043a\u043e\u043f\u043b\u0435\u043d\u0438\u044f|\u0411\u0443\u0445\u0433\u0430\u043b\u0442\u0435\u0440\u0438\u0438|\u0420\u0430\u0441\u0447\u0435\u0442\u0430)"
    r"|(?:Information|Accumulation|Accounting|Calculation)Registers)"
    r"\s*\[([^\]\n]*)\]\s*\.\s*"
    r"(?:\u0421\u043e\u0437\u0434\u0430\u0442\u044c\u041d\u0430\u0431\u043e\u0440\u0417\u0430\u043f\u0438\u0441\u0435\u0439|CreateRecordSet)\s*\(",
    re.IGNORECASE,
)

# Потолок доказательства: фрагмент кода, а не тело метода.
_EVIDENCE_MAX_CHARS = 200

# Виды строк source='unresolved' (колонка register_movements.kind).
MOVEMENT_KIND_DYNAMIC = "dynamic_name"
MOVEMENT_KIND_UNKNOWN = "unknown_register"
MOVEMENT_SOURCE_UNRESOLVED = "unresolved"


def _evidence_of(text: str, start: int, end: int) -> str:
    """Ограниченный по длине фрагмент ОРИГИНАЛА, доказавший строку."""
    fragment = " ".join(text[start:end].split())
    if len(fragment) > _EVIDENCE_MAX_CHARS:
        fragment = fragment[: _EVIDENCE_MAX_CHARS - 1] + "\u2026"
    return fragment


_REGISTER_CATALOG_DIRS = (
    "InformationRegisters",
    "AccumulationRegisters",
    "AccountingRegisters",
    "CalculationRegisters",
)

# v1.47.0 (issue #42): головы видов регистров в канонической ссылке `<Голова>.<Имя>` (`register_ref` объявленного
# состава движений) — каталог без конечной `s`. По ним обратный ход объявленного состава ищет регистр по имени.
_REGISTER_REF_HEADS = tuple(cat[:-1] for cat in _REGISTER_CATALOG_DIRS)


def _known_register_names(base: Path) -> frozenset[str]:
    """Имена всех регистров конфигурации (нижний регистр) — по каталогам на диске.

    Четыре ``iterdir``: дешевле и полнее, чем выборка из ``object_synonyms`` (у регистра
    может не быть ни синонима, ни модуля). Нужен для отбраковки ложных имён,
    извлечённых из ManagerModule: сам регекс однозначен, но сверка защищает от
    мусорных имён на конфигурациях, которые мы не мерили.
    """
    names: set[str] = set()
    for cat in _REGISTER_CATALOG_DIRS:
        d = base / cat
        if not d.is_dir():
            continue
        try:
            for entry in d.iterdir():
                if entry.is_dir():
                    names.add(entry.name.lower())
                elif entry.suffix.lower() in (".xml", ".mdo"):
                    names.add(entry.stem.lower())
        except OSError:
            continue
    return frozenset(names)


# v1.47.0 (Д13): таблица движений БГУ — модуль менеджера документа называет регистр литералом
# `ТаблицыДляДвижений.Вставить("<Регистр>", …)` / `ТаблицыЗапроса.Добавить("<Регистр>")`, а пишет общий
# `ПроведениеСервер.ОтразитьДвиженияПоРегистрам`. Строка `register_movements` — только если имя есть в каталоге
# регистров (сверка при вставке, как у `manager_code`); иное имя — просто таблица, строки нет вовсе. Голова
# бывает свойством структуры (`ДополнительныеСвойства.ТаблицыДляДвижений.Вставить(…)` — так в большинстве модулей
# БГУ), поэтому слева отсекается только символ слова, а не точка.
MOVEMENT_SOURCE_TABLE = "movement_table"
_MOVEMENT_TABLE_RE = re.compile(
    r"(?<!\w)(?:ТаблицыДляДвижений\s*\.\s*Вставить|ТаблицыЗапроса\s*\.\s*Добавить)\s*\(\s*\"(\w+)\"",
    re.IGNORECASE,
)
# Внутренний источник строки делегата «регистр по имени» модуля объекта: при вставке литерал из каталога
# регистров становится строкой `code`, иной — `unresolved/unknown_register` (как раскрытие на чтении). В таблицу
# этот источник не попадает.
_MOVEMENT_SOURCE_BY_NAME = "code_by_name"


# Идентификатор — непустой литерал целиком, а не \w+: БСП допускает список
# «Акт,Счет», и прежний \w+ терял такую команду целиком.
# v1.47.0: переехал из bsl_helpers вместе с `_pf_call_args` и делегатами «регистр по имени» — им пользуется и
# сборщик (`_extract_movements`), а bsl_index импортировать bsl_helpers не может; хелперы импортируют обратно.
_PF_ID_LITERAL_RE = re.compile(r'"((?:[^"]|"")+)"')


def _pf_call_args(text: str, start: int) -> list[str]:
    """Аргументы вызова от позиции сразу после `(` — балансом скобок и кавычек
    (`""` внутри строки 1С — экранированная кавычка). Регулярка `[^,]+` рвётся на
    `НСтр("…, …")`, поэтому аргументы разбираются посимвольно."""
    args: list[str] = []
    cur: list[str] = []
    depth, i, in_str = 0, start, False
    while i < len(text):
        ch = text[i]
        if in_str:
            cur.append(ch)
            if ch == '"':
                if text[i + 1 : i + 2] == '"':
                    cur.append('"')
                    i += 1
                else:
                    in_str = False
        elif ch == '"':
            in_str = True
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            if depth == 0:
                args.append("".join(cur))
                return args
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    return args  # незакрытый вызов: что успели разобрать


# Делегаты, которые пишут набор движений по ИМЕНИ регистра из аргумента (v1.43.0):
# (модуль, метод) в нижнем регистре → индекс аргумента (с нуля) с именем регистра.
# Таблица, а не общее правило «процедура пишет Движения[<параметр>]»: среди таких процедур
# есть очистка (УдалитьДвиженияДокумента — Движения[Имя].Очистить()), и общее правило дало
# бы ложные движения. Каждая запись — с замером:
#   БГУ: ПроведениеСервер.ОтразитьДвиженияПоРегистру(ДополнительныеСвойства, Движения, Отказ, ИмяТаблицы)
#        — тело: Движения[ИмяТаблицы].Записывать = Истина; …Загрузить(…); 184 вызова в 60 модулях
#        объектов документов. В ERP (ПроведениеДокументов.ОтразитьДвижения) из модулей объектов
#        документов не вызывается — записи нет.
# v1.47.0: и строка сборщика (`_extract_movements`, модуль объекта); раскрытие на чтении остаётся для
# индекса прежнего поколения и расширений.
_REGISTER_BY_NAME_DELEGATES: dict[tuple[str, str], int] = {
    ("проведениесервер", "отразитьдвиженияпорегистру"): 3,
}
_REGISTER_BY_NAME_CALL_RE = re.compile(r"(?<![\w.])(\w+)\s*\.\s*(\w+)\s*\(", re.IGNORECASE)


def _register_by_name_refs(
    body: str, *, masks: tuple[str, str] | None = None
) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """``(литеральные (имя, строка), вычисляемые (выражение, строка))`` вызовов делегатов
    ``_REGISTER_BY_NAME_DELEGATES``. Две маски одной длины (приём ``_parse_print_commands``):
    вызов ищется по коду без комментариев и строк, аргументы читаются с содержимым строк —
    имя регистра лежит в литерале. Аргумент может быть перенесён и отделён комментарием."""
    literal: list[tuple[str, int]] = []
    dynamic: list[tuple[str, int]] = []
    # Дешёвый префильтр по сырому тексту: маска всего модуля стоит десятки миллисекунд, а
    # функцию зовут на каждом find_register_movements — у 99 % документов делегата нет.
    low = body.casefold()
    if not any(method in low for _module, method in _REGISTER_BY_NAME_DELEGATES):
        return literal, dynamic
    if masks is not None:
        # v1.48.0: те же две маски, уже посчитанные разбором модуля (`_extract_movements`).
        code, text = masks
    else:
        lines = body.splitlines()
        code = "\n".join(mask_comments_and_strings(lines))
        text = "\n".join(mask_comments_and_strings(lines, keep_string_content=True))
    for m in _REGISTER_BY_NAME_CALL_RE.finditer(code):
        pos = _REGISTER_BY_NAME_DELEGATES.get((m.group(1).casefold(), m.group(2).casefold()))
        if pos is None:
            continue
        line_no = code.count("\n", 0, m.start()) + 1
        args = _pf_call_args(text, m.end())
        arg = args[pos].strip() if len(args) > pos else ""
        lit = _PF_ID_LITERAL_RE.fullmatch(arg)
        if lit and re.fullmatch(r"\w+", lit.group(1)):
            literal.append((lit.group(1), line_no))
        else:
            dynamic.append((arg[:80] or f"{m.group(1)}.{m.group(2)}", line_no))
    return literal, dynamic


# ---------------------------------------------------------------------------
# Region parser (stack-based #Область/#КонецОбласти)
# ---------------------------------------------------------------------------
_REGION_OPEN_RE = re.compile(r"^\s*#(?:Область|Region)\s+(\S.*)$", re.IGNORECASE)
_REGION_CLOSE_RE = re.compile(r"^\s*#(?:КонецОбласти|EndRegion)\b", re.IGNORECASE)


def _parse_regions(lines: list[str]) -> list[dict]:
    """Parse #Область/#КонецОбласти directives, return regions with line ranges."""
    regions: list[dict] = []
    stack: list[dict] = []
    for lineno, raw in enumerate(lines, 1):
        # Обе директивы начинаются с «#»: строку без него регулярками не проверяем.
        if "#" not in raw:
            continue
        stripped = raw.strip()
        # Skip comment lines (// #Область is a commented-out directive)
        if stripped.startswith("//"):
            continue
        m = _REGION_OPEN_RE.match(raw)
        if m:
            name = m.group(1).strip()
            if not name:
                continue
            entry = {"name": name, "line": lineno, "end_line": None}
            stack.append(entry)
            regions.append(entry)
            continue
        if _REGION_CLOSE_RE.match(raw):
            if stack:
                stack[-1]["end_line"] = lineno
                stack.pop()
            # else: extra #КонецОбласти — ignore
    return regions


# ---------------------------------------------------------------------------
# Module header comment extractor
# ---------------------------------------------------------------------------
_HEADER_LICENSE_MARK = "Copyright"
# Маркер доработки или условной сборки: `//++ НЕ УТ`, `// +++ <команда>; <автор>; <дата>`, `//-- ...`.
# Строка блока уже без `//` и одного пробела; больший отступ — подпункт списка, а не маркер.
_HEADER_MARKER_RE = re.compile(r"\+\+|--")
# Потолок текста шапки модуля, который хранит индекс и ищет search_module_headers. Полный текст
# длиннее — изменение сборщика; хелпер помечает строку, упёршуюся в потолок (v1.44.0).
HEADER_COMMENT_MAX_CHARS = 500


def _extract_header_comment(lines: list[str], max_chars: int = HEADER_COMMENT_MAX_CHARS) -> str | None:
    """Шапка модуля: первый блок //-комментариев, который НЕ является лицензией.

    ``None`` — в начале модуля комментария нет; ``""`` — есть только блок лицензии (Copyright):
    факт шапки хранится, текст лицензии — нет (шум в 60-70 % модулей). Блок-лицензия
    пропускается, и берется СЛЕДУЮЩИЙ блок. Строки-маркеры ``++``/``--`` в НАЧАЛЕ блока —
    служебные, не шапка: срезаются вместе с пустыми строками между ними, а блок из одних
    маркеров пропускается, как лицензия. Строки ``#Если``/``#If`` между блоками поиск не
    обрывают; ``#Область``/``#Region``, объявления, ``Перем`` и любой код — обрывают.
    """
    had_license = False
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        low = s.lower()
        if s.startswith("//"):
            block: list[str] = []
            while i < n and lines[i].strip().startswith("//"):
                t = lines[i].strip()[2:]
                block.append(t[1:] if t.startswith(" ") else t)
                i += 1
            text = "\n".join(block)
            if _HEADER_LICENSE_MARK in text:
                had_license = True
                continue
            k, marker = 0, False
            while k < len(block):
                if _HEADER_MARKER_RE.match(block[k]):
                    marker = True
                elif block[k].strip():
                    break
                k += 1
            if marker:
                if k == len(block):
                    continue  # блок из одних маркеров — не шапка, как и лицензия
                text = "\n".join(block[k:])
            return text[:max_chars]
        if low.startswith("#если") or low.startswith("#if"):
            i += 1
            continue
        break  # #Область, объявление, Перем, &Директива, любой код — шапки дальше нет
    return "" if had_license else None


class FileResult(NamedTuple):
    """Result of processing a single .bsl file."""

    info: BslFileInfo
    mtime: float
    size: int
    methods: list[dict]
    # (method_idx, callee_name, line, via, kind) — v17: via/kind см. _extract_calls_from_body
    raw_calls: list[tuple[int, str, int, str | None, str | None]]
    movements: list[tuple[str, str, str]]  # (register_name, source, rel_path)
    regions: list[dict] = []
    # None — шапки нет; '' — только лицензия (v17); иначе текст шапки.
    header_comment: str | None = None
    # (object_ref, member_path, usage_kind, line) — reverse code-usages (v1.14.0)
    code_usages: tuple[tuple[str, str | None, str, int], ...] = ()
    # v17: имя получателя обёртки запуска в тексте (``_has_launch_marker``); None — граф выключен.
    launch_marker: bool | None = None


class _BulkInsertStats:
    """Итоги записи BSL (``IndexBuilder._bulk_insert_batches``): счётчики для журнала сборки и результаты с
    движениями — без методов и вызовов, для ``_movement_rows_for_insert`` после записи метаданных."""

    def __init__(self) -> None:
        self.modules = 0
        self.methods = 0
        self.calls = 0
        self.movement_results: list[FileResult] = []


_MOVEMENTS_INSERT_SQL = (
    "INSERT INTO register_movements (document_name, register_name, source, file, evidence, kind) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)


def _movement_rows_for_insert(results, known_registers: frozenset[str]) -> tuple[list[tuple], int]:
    """Строки ``register_movements`` из результатов разбора файлов.

    ЕДИНАЯ точка на все три маршрута вставки (полная сборка и обе ветки update):
    правило «литерал не из каталога регистров движением не становится» обязано
    звучать одинаково везде, иначе индекс разойдётся сам с собой.

    v16: отбракованный литерал больше НЕ исчезает молча — он возвращается строкой
    ``source='unresolved'`` с ``kind='unknown_register'``. ``register_name`` у таких
    строк ПУСТ намеренно: ``find_register_writers`` ищет документы по
    ``register_movements.register_name``, и литерал там заставил бы его отвечать
    документами по несуществующему регистру, то есть менял бы его контракт мимо
    задачи. Сам литерал виден человеку в ``evidence`` и в поиске не участвует.
    """
    rows: list[tuple] = []
    dropped = 0
    for r in results:
        if not r.movements or not r.info.object_name:
            continue
        # v1.47.0: строка `code` делегата дополняет прямые `Движения.X` того же модуля, а не повторяет их — ключ
        # раскрытия на чтении (`_merge_movement_rows`: регистр без учёта регистра букв, источник, файл; у результата
        # один файл); повторный вызов делегата с тем же регистром — та же одна строка (первый вызов). Иначе улики
        # разведут строки в `SELECT DISTINCT` ридера, а ответ хелпера без улики отдаст одинаковые.
        code_names = {reg.casefold() for reg, source, *_rest in r.movements if source == "code"}
        for reg_name, source, file_path_str, evidence, kind in r.movements:
            # v1.47.0: таблица движений с именем вне каталога регистров — просто таблица, а не обращение к
            # регистру: строки нет вовсе (в отличие от `manager_code`, где литерал — в выражении менеджера).
            if source == MOVEMENT_SOURCE_TABLE and reg_name.lower() not in known_registers:
                continue
            # v1.47.0: делегат «регистр по имени» модуля объекта — та же развилка, что у раскрытия на чтении:
            # литерал из каталога — строка `code`, иной — `unresolved/unknown_register` с литералом в `evidence`.
            if source == _MOVEMENT_SOURCE_BY_NAME:
                if reg_name.lower() in known_registers:
                    if reg_name.casefold() not in code_names:
                        code_names.add(reg_name.casefold())
                        rows.append((r.info.object_name, reg_name, "code", file_path_str, evidence, None))
                else:
                    rows.append(
                        (
                            r.info.object_name,
                            "",
                            MOVEMENT_SOURCE_UNRESOLVED,
                            file_path_str,
                            reg_name,
                            MOVEMENT_KIND_UNKNOWN,
                        )
                    )
                continue
            if source == "manager_code" and reg_name.lower() not in known_registers:
                dropped += 1
                rows.append(
                    (
                        r.info.object_name,
                        "",
                        MOVEMENT_SOURCE_UNRESOLVED,
                        file_path_str,
                        evidence,
                        MOVEMENT_KIND_UNKNOWN,
                    )
                )
                continue
            rows.append((r.info.object_name, reg_name, source, file_path_str, evidence, kind))
    return rows, dropped


def _extract_movements(
    content: str,
    info: BslFileInfo,
    rel_path: str,
    *,
    masked: list[str] | None = None,
    comments_only: str | None = None,
) -> list[tuple[str, str, str, str, str | None]]:
    """Extract register movements from Document modules (in-band, no extra I/O).

    v1.33.0: ни один регекс больше не работает по СЫРОМУ тексту.
      * ``full`` — комментарии И строковые литералы погашены. По ней идут регексы,
        читающие имя из КОДА: ``Движения.X``, ``ТекстЗапросаТаблицаX``. Иначе
        ``// Движения.X`` и ``"Движения.X"`` попадали в таблицу как настоящая запись.
      * ``comments_only`` — погашены только комментарии, литералы целы. По ней идут
        ``_ERP_MECHANISM_RE`` и ``_ADAPTED_REG_RE``: они по замыслу читают имя ИЗ
        литерала, полная маска убила бы сигнал. Работа по сырому тексту тащила
        закомментированные ``//МеханизмыДокумента.Добавить("X")``.
    """
    if info.category != "Documents":
        return []
    if info.module_type not in ("ObjectModule", "ManagerModule"):
        return []

    results: list[tuple[str, str, str, str, str | None]] = []
    src_lines = content.splitlines()
    # v1.48.0: полная маска — уже посчитанная разбором модуля (`masked` той же `content.splitlines()`), маска только
    # комментариев — одна на модуль: делегат «регистр по имени» получает обе готовыми.
    full = "\n".join(masked if masked is not None else mask_comments_and_strings(src_lines))
    if comments_only is None:
        comments_only = "\n".join(mask_comments_and_strings(src_lines, keep_string_content=True))

    def _row(reg: str, source: str, match, kind: str | None = None):
        return (reg, source, rel_path, _evidence_of(content, match.start(), match.end()), kind)

    if info.module_type == "ObjectModule":
        for m in _MOVEMENTS_RE.finditer(full):
            reg = m.group(1)
            # Belt-and-suspenders: the lookahead already rejects Движения.Method(),
            # but a paren-less Движения.Записать would still capture — drop stop-set names.
            if reg.lower() in _MOVEMENT_METHOD_NOISE:
                continue
            results.append(_row(reg, "code", m))
        # v1.47.0 (П8): делегат «регистр по имени» (`ПроведениеСервер.ОтразитьДвиженияПоРегистру(…, "<Регистр>")`) —
        # строка сборщика: литерал сверяется с каталогом регистров при вставке (`_MOVEMENT_SOURCE_BY_NAME`),
        # вычисляемое имя — `unresolved/dynamic_name` с выражением в `evidence`, как у раскрытия на чтении.
        by_name_literal, by_name_dynamic = _register_by_name_refs(content, masks=(full, comments_only))
        for reg, line_no in by_name_literal:
            evidence = (
                " ".join(src_lines[line_no - 1].split())[:_EVIDENCE_MAX_CHARS] if line_no <= len(src_lines) else ""
            )
            results.append((reg, _MOVEMENT_SOURCE_BY_NAME, rel_path, evidence, None))
        for expr, _line_no in by_name_dynamic:
            results.append(("", MOVEMENT_SOURCE_UNRESOLVED, rel_path, expr, MOVEMENT_KIND_DYNAMIC))
    elif info.module_type == "ManagerModule":
        # v1.47.0 (Д13): таблица движений БГУ. Совпадение — по маске `comments_only` (литерал цел), голова
        # обязана быть кодом и по маске `full` (те же смещения, приём `_MANAGER_INDEXER_RE`): в литерале или
        # комментарии строки нет.
        for m in _MOVEMENT_TABLE_RE.finditer(comments_only):
            head_end = m.start(1) - 1
            if full[m.start() : head_end] != comments_only[m.start() : head_end]:
                continue
            results.append(_row(m.group(1), MOVEMENT_SOURCE_TABLE, m))
        for m in _ERP_MECHANISM_RE.finditer(comments_only):
            results.append(_row(m.group(1), "erp_mechanism", m))
        for m in _MANAGER_TABLE_RE.finditer(full):
            results.append(_row(m.group(1), "manager_table", m))
        # ИЗВЕСТНАЯ ГРАНИЦА (не регресс v1.33.0): `_ADAPTED_PROC_RE` ищет границы функции
        # по `comments_only`, где литералы целы, поэтому строка `"КонецФункции"` ВНУТРИ
        # литерала обрывает блок раньше и следующие `ИмяРегистра = "X"` теряются. В v14
        # поиск шёл по сырому тексту с тем же эффектом. Лечится разделением: границы
        # функции искать по полной маске, а имя — по `comments_only`; на боевых
        # конфигурациях случай не встретился, поэтому в этот релиз не входит.
        adapted_match = _ADAPTED_PROC_RE.search(comments_only)
        if adapted_match:
            for m in _ADAPTED_REG_RE.finditer(adapted_match.group(1)):
                # Смещения этого matcher'а считаны ВНУТРИ group(1), а не по всему
                # тексту, поэтому доказательством служит сам литерал.
                results.append((m.group(1), "adapted", rel_path, _evidence_of(m.group(0), 0, len(m.group(0))), None))
        # Имя регистра берётся из КОДА, поэтому маска ``full``. Отбраковка по каталогу
        # регистров идёт при ВСТАВКЕ: per-file экстрактор каталога не видит.
        for m in _MANAGER_RECORDSET_RE.finditer(full):
            results.append(_row(m.group(1), "manager_code", m))
        # v16: ИНДЕКСАТОРНАЯ форма. Совпадение ищется по ``full`` (это доказывает,
        # что перед нами настоящий код, а не текст в комментарии), а СОДЕРЖИМОЕ
        # скобок берётся по ТЕМ ЖЕ смещениям из ``comments_only``: маска по
        # построению СОХРАНЯЕТ ДЛИНУ, поэтому смещения применимы к обеим строкам, а
        # `comments_only` гасит только комментарии и литерал оставляет целым.
        # Вторая маска уже посчитана выше — второго прохода не появляется.
        for m in _MANAGER_INDEXER_RE.finditer(full):
            masked_key = (m.group(1) or "").strip()
            if len(masked_key) >= 2 and masked_key[0] == masked_key[-1] and masked_key[0] in ('"', "'"):
                # Статический индексатор: имя известно, строка идёт обычным
                # manager_code и проходит штатную сверку с каталогом регистров.
                raw_key = comments_only[m.start(1) : m.end(1)].strip()
                literal = raw_key[1:-1].strip() if len(raw_key) >= 2 else ""
                if literal:
                    results.append(_row(literal, "manager_code", m))
                    continue
            results.append(_row("", MOVEMENT_SOURCE_UNRESOLVED, m, MOVEMENT_KIND_DYNAMIC))

    return results


def _process_single_file(
    file_path: Path,
    base_path: str,
    build_calls: bool,
) -> FileResult | None:
    """Process a single .bsl file: parse metadata, methods, optionally calls and movements.

    Returns:
        FileResult namedtuple or None on error.
    """
    try:
        st = file_path.stat()
        mtime = st.st_mtime
        size = st.st_size
    except OSError:
        return None

    info = parse_bsl_path(str(file_path), base_path)

    try:
        with open(file_path, encoding="utf-8-sig", errors="replace") as f:
            content = f.read()
    except OSError:
        return None

    lines = content.splitlines()
    line_states: list[bool] = []
    masked = mask_comments_and_strings(lines, line_states=line_states)
    methods = _parse_procedures_from_lines(lines, masked=masked)

    raw_calls: list[tuple[int, str, int, str | None, str | None]] = []
    launch_marker: bool | None = None
    if build_calls:
        # v17: разбор запусков по имени — только в файлах с маркером (~5 % модулей ЕРП); контекст
        # получателя обёртки — только у процедур с реальным совпадением вне строк/комментариев.
        launch_marker = _has_launch_marker(content)
        launch_plan = (
            _module_launch_contexts(lines, methods, file_path, base_path, info, masked=masked)
            if launch_marker
            else None
        )
        target_locals = _launch_target_locals(methods, file_path, base_path, info, masked) if launch_plan else None
        for method_idx, method in enumerate(methods):
            start = method["line"]
            end = method["end_line"] if method["end_line"] else len(lines)
            scan, ctx = launch_plan[method_idx] if launch_plan else (False, None)
            for callee_name, call_line, via, kind in _extract_calls_from_body(
                lines,
                start,
                end,
                scan,
                launch_receiver_context=ctx,
                launch_target_local=target_locals(method) if scan and target_locals else None,
                signature_tail=_signature_tail(method),
                module_mask=(masked, line_states),
            ):
                raw_calls.append((method_idx, callee_name, call_line, via, kind))

    # In-band: extract register movements from Document modules (no extra I/O)
    rel_path = info.relative_path
    movements = _extract_movements(content, info, rel_path, masked=masked)

    # In-band: parse regions and header comment (zero extra I/O)
    regions = _parse_regions(lines)
    header_comment = _extract_header_comment(lines)

    # In-band: reverse code-usages of metadata objects (zero extra I/O).
    # Built unconditionally (like movements/regions) — the table is code-derived
    # and must be populated even when metadata indexing is disabled (--no-metadata).
    code_usages = tuple(_extract_code_usages(lines))

    return FileResult(
        info,
        mtime,
        size,
        methods,
        raw_calls,
        movements,
        regions,
        header_comment,
        code_usages,
        launch_marker,
    )


# v1.48.0: разбор BSL в процессах — только когда файлов больше порога: малой дельте и небольшой выгрузке старт
# пула spawn дороже самого разбора (последовательно — те же функции в координаторе, данные те же).
_PARALLEL_MIN_BSL_FILES = 256


def _large_export(base_path: str) -> bool:
    """Выгрузка крупнее порога параллельного разбора (``.bsl`` больше ``_PARALLEL_MIN_BSL_FILES``): у неё пул процессов
    в начале сборки (обход BSL — его задачей), прогрев в задачах и в последовательном режиме (``_large_sequential_warm``)
    и фоновая опись снимка. Счёт — тем же ``rglob``, что обнаружение BSL, и обрывается на первом файле сверх порога: у
    крупной выгрузки это доли секунды, а не полный обход."""
    found = itertools.islice(Path(base_path).rglob("*.bsl"), _PARALLEL_MIN_BSL_FILES + 1)
    return sum(1 for _ in found) > _PARALLEL_MIN_BSL_FILES


def _discover_bsl(base_path: str) -> list[Path]:
    """Задача пула сборки (v1.51.0): обнаружение BSL крупной выгрузки — прежний обход координатора
    ``sorted(rglob("*.bsl"))``, тот же список и порядок; в процессе-воркере он не делит GIL с потоками координатора."""
    return sorted(Path(base_path).rglob("*.bsl"))


def _parse_bsl_batch(paths: list[Path], base_path: str, build_calls: bool) -> list[FileResult]:
    """Задача воркера сборки: разбор порции BSL в исходном порядке. Непрочитанный файл (``None``) в результат не
    попадает — как прежде. v1.51.0: модули порции прогреваются потоками на окно в размер порции (``_WarmAhead`` — в
    воркере и у крупной выгрузки в последовательном режиме); разбор — прежний, в этом потоке."""
    results: list[FileResult] = []
    with _WarmAhead(paths, window=len(paths)) as warm:
        for file_path in warm:
            result = _process_single_file(file_path, base_path, build_calls)
            if result is not None:
                results.append(result)
    return results


def _parse_bsl_files(paths: list[Path], base_path: str, build_calls: bool) -> list[FileResult]:
    """Разбор списка BSL в памяти (дельта git-быстрого пути): больше ``_PARALLEL_MIN_BSL_FILES`` — в процессах,
    иначе — в координаторе; порядок результатов — порядок ``paths``."""
    workers, _workers_source = resolve_index_workers()
    if len(paths) <= _PARALLEL_MIN_BSL_FILES:
        workers = 1
    results: list[FileResult] = []
    with IndexTaskPool(workers, label="update") as pool:
        for blob in pool.map_ordered(
            _parse_bsl_batch,
            ((batch, base_path, build_calls) for batch in bsl_batches(paths, pool.workers)),
            window=4 * pool.workers,
        ):
            results.extend(pickle.loads(blob))
    return results


def _collector_threads() -> int:
    """Ширина внутренних пулов потоков коллекторов. В воркере сборки — один поток: бюджет CPU у задач общий
    (``_index_workers``), а вложенный пул только спорит за GIL. v1.51.0: при одном потоке разбор идёт по порядку, а
    файлы задачи прогреваются на окно вперёд (``_WarmAhead``): потоки прогрева ждут открытия файла, а не CPU."""
    return 1 if in_index_worker() else min(os.cpu_count() or 4, 8)


# ---------------------------------------------------------------------------
# Role rights rows (XML разбирает bsl_xml_parsers.parse_rights_for_index)
# ---------------------------------------------------------------------------
# Both CF (Rights.xml) and EDT (.rights) use the same XML format:
#   <object>
#     <name>Category.ObjectName</name>
#     <right><name>Read</name><value>true</value></right>
#   </object>
def _role_rights_rows(granted: list[dict], role_name: str, file_path: str) -> list[tuple[str, str, str, str]]:
    """Строки role_rights ``(role_name, object_name, right_name, file)`` из выданных прав
    (форма ``parse_rights_xml``)."""
    results: list[tuple[str, str, str, str]] = []
    for entry in granted:
        full_name = entry["object"]
        for right in entry["rights"]:
            results.append((role_name, full_name, right, file_path))
    return results


def _role_rights_to_references(
    role_rights_rows: list[tuple[str, str, str, str]],
) -> list[tuple]:
    """Convert role_rights rows into metadata_references rows (one per (role, object)).

    v1.50.0 (П10, П5, Д8, Д7): цель — ОБЪЕКТ любого из 47 видов (`canonicalize_object_ref`): права на члены объекта
    (реквизит, ТЧ, команда) — строка на сам объект, вложенная подсистема — на последнюю в цепочке; права на саму
    конфигурацию (`Configuration.X`) объектом не становятся. Таблица `role_rights` (сырые имена прав) не меняется."""
    from rlm_tools_bsl.bsl_xml_parsers import canonicalize_object_ref

    seen: set[tuple[str, str]] = set()
    out: list[tuple] = []
    for role_name, object_name, _right_name, file_path in role_rights_rows:
        canon = canonicalize_object_ref(object_name)
        if not canon:
            continue
        key = (role_name, canon)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            (
                role_name,
                "Roles",
                canon,
                "role_rights",
                f"Role.{role_name}.Rights",
                file_path,
                None,
            )
        )
    return out


class _RoleData(NamedTuple):
    """Итог одного прохода по файлам прав — три таблицы из ОДНОГО чтения.

    Заводить второй проход ради флага нельзя: на боевой конфигурации это 2159
    файлов общим весом 242 МБ (самый крупный — 26 МБ).
    """

    rights: list[tuple[str, str, str, str]]
    flags: list[tuple[str, int, str]]
    exclusions: list[tuple[str, str, str, str]]


def _insert_role_flags(conn: sqlite3.Connection, data: "_RoleData") -> None:
    """Перезалить role_flags / role_exclusions из свежего прохода по файлам прав.

    Одна точка на ВСЕ три маршрута (build и обе ветки update): разъехавшись, они
    дали бы индекс, где флаг роли протух, а `index info` отрапортовал успех.
    """
    for table in ("role_flags", "role_exclusions"):
        try:
            conn.execute(f"DELETE FROM {table}")  # noqa: S608
        except sqlite3.OperationalError:
            return
    if data.flags:
        conn.executemany(
            "INSERT INTO role_flags (role_name, set_for_new_objects, file) VALUES (?, ?, ?)",
            data.flags,
        )
    if data.exclusions:
        conn.executemany(
            "INSERT INTO role_exclusions (role_name, object_name, right_name, file) VALUES (?, ?, ?, ?)",
            data.exclusions,
        )


def _rights_file_items(base_path: str) -> list[tuple[str, Path]]:
    """Файлы прав ``(роль, путь)`` в порядке сборки: сначала CF ``Roles/*/Ext/Rights.xml``, затем EDT
    ``Roles/*/*.rights``."""
    base = Path(base_path)

    # Find all rights files
    rights_files: list[tuple[str, Path]] = []

    # v1.47.0: каталог `Roles` в корне — маски от него, без рекурсивного `**`: тот обходит всё дерево (на крупной
    # ERP-конфигурации ~20 с из ~25 с фазы прав). Состав и порядок прежние: `**` первыми отдаёт совпадения самого
    # корня. Нет `Roles` в корне (контейнер, конфигурации глубже) — прежний рекурсивный поиск.
    prefix = "" if (base / "Roles").is_dir() else "**/"

    # CF format: Roles/*/Ext/Rights.xml
    for f in base.glob(f"{prefix}Roles/*/Ext/Rights.xml"):
        role_name = f.parent.parent.name
        rights_files.append((role_name, f))

    # EDT format: Roles/*/*.rights
    for f in base.glob(f"{prefix}Roles/*/*.rights"):
        role_name = f.parent.name
        rights_files.append((role_name, f))
    return rights_files


def _rights_file_data(base: Path, item: tuple[str, Path]) -> _RoleData:
    """Три выхода одного файла прав — одним чтением и одним разбором (``parse_rights_for_index``)."""
    from rlm_tools_bsl.bsl_xml_parsers import parse_rights_for_index

    role_name, f = item
    try:
        content = f.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return _RoleData([], [], [])
    rel = f.relative_to(base).as_posix()
    # Исключения хранятся ТОЛЬКО у флагованных ролей: у обычной роли запись с
    # false означает просто «право не выдано», и таких на боевой конфигурации
    # сотни тысяч — таблица выросла бы на порядок без единого потребителя.
    # Поэтому парсер и считает их только у флагованной роли.
    granted, flagged, denied = parse_rights_for_index(content)
    rights = _role_rights_rows(granted, role_name, rel)
    flags = [(role_name, 1 if flagged else 0, rel)]
    exclusions: list[tuple[str, str, str, str]] = []
    for entry in denied:
        for right in entry.get("rights") or []:
            exclusions.append((role_name, entry["object"], right, rel))
    return _RoleData(rights, flags, exclusions)


def _merge_role_data(parts: Iterable[_RoleData]) -> _RoleData:
    """Склейка выходов файлов прав в порядке файлов (от него зависит дедуп ссылок ``role_rights``)."""
    all_rights: list[tuple[str, str, str, str]] = []
    all_flags: list[tuple[str, int, str]] = []
    all_exclusions: list[tuple[str, str, str, str]] = []
    for batch in parts:
        all_rights.extend(batch.rights)
        all_flags.extend(batch.flags)
        all_exclusions.extend(batch.exclusions)
    return _RoleData(all_rights, all_flags, all_exclusions)


def _rights_batch_data(base_path: str, items: list[tuple[str, Path]]) -> _RoleData:
    """Задача воркера сборки (v1.48.0): права порции файлов в исходном порядке. v1.51.0: файлы порции прогреваются на
    окно вперёд (``_WarmAhead`` — в воркере и у крупной выгрузки в последовательном режиме)."""
    base = Path(base_path)
    with _WarmAhead(items, operator.itemgetter(1)) as warm:
        return _merge_role_data(_rights_file_data(base, item) for item in warm)


def _collect_role_data(base_path: str) -> _RoleData:
    """Права, флаг ``setForNewObjects`` и исключения — за один проход по файлам прав и один разбор
    каждого файла (``parse_rights_for_index``)."""
    base = Path(base_path)
    rights_files = _rights_file_items(base_path)
    batches: list[_RoleData] = []
    if len(rights_files) > 1:
        with ThreadPoolExecutor(max_workers=_collector_threads()) as pool:
            batches = list(pool.map(functools.partial(_rights_file_data, base), rights_files))
    elif rights_files:
        batches = [_rights_file_data(base, rights_files[0])]
    return _merge_role_data(batches)


_ROLE_TABLES = ("role_rights", "role_flags", "role_exclusions")
_ROLE_RIGHTS_INSERT = "INSERT INTO role_rights (role_name, object_name, right_name, file) VALUES (?, ?, ?, ?)"
# v1.48.0: файлы прав Git-дельты — дословно маски прежнего обнаружения (`_rights_file_items`) от корня `Roles`.
_CF_RIGHTS_DELTA_RE = re.compile(r"^Roles/(?P<role>[^/]+)/Ext/Rights\.xml$")
_EDT_RIGHTS_DELTA_RE = re.compile(r"^Roles/(?P<role>[^/]+)/[^/]+\.rights$")
_RIGHTS_LIKE_RE = re.compile(r"(?:^|/)roles/.*(?:/ext/rights\.xml|\.rights)$", re.IGNORECASE)


def _insert_role_rights_refs(conn: sqlite3.Connection, role_rights: list[tuple[str, str, str, str]]) -> None:
    """Ссылки ``role_rights`` в ``metadata_references`` (категория ``Roles``) — по строкам прав."""
    rr_refs = _role_rights_to_references(role_rights)
    if rr_refs:
        try:
            conn.executemany(
                "INSERT INTO metadata_references "
                "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rr_refs,
            )
        except sqlite3.OperationalError:
            pass


def _refresh_rights_selective(conn: sqlite3.Connection, base_path: str, delta_paths: Iterable[str]) -> bool:
    """Права Git-пути по самой дельте (v1.48.0): перечитать ровно файлы прав из дельты и заменить их строки
    ``role_rights``/``role_flags``/``role_exclusions`` по ``file``; ссылки ``role_rights`` в ``metadata_references`` —
    производная проекция с дедупом (роль, объект) — пересобрать ЦЕЛИКОМ из итоговой ``role_rights``: DELETE
    bulk-fallback категории ``Roles`` стирает ссылки всех ролей.

    ``False`` — нужен прежний полный проход: корня ``Roles`` нет (контейнер, рекурсивные маски), строки прежнего
    прохода — не под корнем ``Roles``, путь прав из дельты не совпадает с масками или каталог роли на диске в другом
    регистре, строки прав записаны с написанием пути, которого прежний проход уже не дал бы (каталог роли переименован
    только регистром между операциями), у роли больше одного файла прав (дедуп ссылок зависел бы от порядка файлов).
    Пути строк прежний проход берёт из обхода — с написанием диска, а дельта и строки здесь сравниваются по точному
    пути; регистр меняется только у каталога роли (имя объекта метаданных) — ``Roles``, ``Ext``, ``Rights.xml``
    называет платформа. Проверки, решающие до записи, идут до неё; после записи — только последняя, и прежний полный
    проход тогда перезаписывает таблицы целиком."""
    base = Path(base_path)
    listing: dict[Path, set[str] | None] = {}
    if not (base / "Roles").is_dir():
        return False
    try:
        for table in _ROLE_TABLES:
            if conn.execute(f"SELECT 1 FROM {table} WHERE file NOT LIKE 'Roles/%' LIMIT 1").fetchone():  # noqa: S608
                return False
    except sqlite3.OperationalError:
        return False
    items: dict[str, tuple[str, Path]] = {}
    for path in delta_paths:
        m = _CF_RIGHTS_DELTA_RE.match(path) or _EDT_RIGHTS_DELTA_RE.match(path)
        if m is None:
            if _RIGHTS_LIKE_RE.search(path):
                return False
            continue
        role = m["role"]
        if _spelling(base / "Roles", role, listing) == "case":
            return False
        items[path] = (role, base / path)
    # Каталог роли, переименованный только регистром между операциями (Git с `core.ignorecase` смену регистра латиницы
    # не видит): прежний полный проход написал бы пути с нынешним написанием — его даёт прежнее обнаружение, у файла из
    # дельты, которого на диске нет, — путь дельты. Строка с иным написанием того же пути — прежний полный проход.
    # У каждого прочитанного файла прав ровно одна строка role_flags — её путей достаточно.
    spelled = {rel.casefold(): rel for rel in items}
    for _role, path in _rights_file_items(base_path):
        rel = path.relative_to(base).as_posix()
        spelled[rel.casefold()] = rel
    if any(spelled.get(rel.casefold(), rel) != rel for (rel,) in conn.execute("SELECT file FROM role_flags")):
        return False
    for rel in sorted(items):
        for table in _ROLE_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE file = ?", (rel,))  # noqa: S608
    data = _merge_role_data(_rights_file_data(base, items[rel]) for rel in sorted(items) if items[rel][1].is_file())
    if data.rights:
        conn.executemany(_ROLE_RIGHTS_INSERT, data.rights)
    if data.flags:
        conn.executemany("INSERT INTO role_flags (role_name, set_for_new_objects, file) VALUES (?, ?, ?)", data.flags)
    if data.exclusions:
        conn.executemany(
            "INSERT INTO role_exclusions (role_name, object_name, right_name, file) VALUES (?, ?, ?, ?)",
            data.exclusions,
        )
    if conn.execute("SELECT 1 FROM role_flags GROUP BY role_name HAVING COUNT(*) > 1 LIMIT 1").fetchone():
        return False
    try:
        conn.execute("DELETE FROM metadata_references WHERE source_category = 'Roles'")
    except sqlite3.OperationalError:
        pass
    rows = [tuple(r) for r in conn.execute("SELECT role_name, object_name, right_name, file FROM role_rights")]
    _insert_role_rights_refs(conn, rows)
    return True


def _collect_role_rights(base_path: str) -> list[tuple[str, str, str, str]]:
    """Collect role rights from all Roles directories.

    Returns list of (role_name, object_name, right_name, file_path).
    """
    return _collect_role_data(base_path).rights


# ---------------------------------------------------------------------------
# Object synonym collection (business-name search)
# ---------------------------------------------------------------------------


def _iter_metadata_xml_files(
    base_path: str,
    *,
    categories: frozenset[str] | None = None,
    _status: dict | None = None,
) -> list[tuple[str, str, str]]:
    """Discover layout-canonical metadata XML/MDO files for `_SYNONYM_CATEGORIES`.

    Same layout-discovery as ``_collect_object_synonyms`` (CF
    ``Cat/Obj/Ext/<Type>.xml`` → CF sibling ``Cat/Obj.xml`` → CF sibling-only
    ``Cat/<Name>.xml`` for EventSubscriptions → EDT ``Cat/Obj/Obj.mdo`` →
    Subsystems recursive), but WITHOUT parsing XML and WITHOUT the synonym
    filter. Used both by ``_collect_object_synonyms`` (which then parses
    synonyms) and by ``bsl_helpers`` extension-pass (which needs the raw
    locator list for XML-only ext objects without ``<Synonym>``).

    When *categories* is ``None`` (default) — all ``_SYNONYM_CATEGORIES`` are scanned.

    ``_status`` (v1.34.0) — ПРИВАТНЫЙ optional sink, который прокидывает только
    helper-путь. Без него legacy builder/delta/direct API, list-return, порядок и
    прежняя exception-семантика не меняются. В status-aware режиме исключение
    ОДНОГО category-worker изолируется в его outcome, уже полученные locator-batches
    возвращаются в прежнем ``pool.map``-порядке, а traversal failure агрегируется
    родителем: иначе поздний ``OSError`` discovery обрывал бы функцию до
    candidate-workers, а внешний ``catch`` заменял бы ранние synonyms пустым списком.

    Returns list of (category, object_name, rel_path_posix).
    """
    base = Path(base_path)
    all_results: list[tuple[str, str, str]] = []

    def _emit(fp: Path, cat: str, obj_name: str, results: list[tuple[str, str, str]]) -> None:
        try:
            rel = fp.relative_to(base).as_posix()
        except ValueError:
            return
        results.append((cat, obj_name, rel))

    def _pick_object_metadata_xml(ext_dir: Path) -> Path | None:
        """Pick an object's metadata XML from its ``Ext/`` directory, deterministically.

        ``iterdir()`` order is filesystem-dependent, so we sort by name for
        reproducibility AND skip ``Predefined.xml`` — it holds predefined items,
        never the object's metadata (attributes/synonyms). Picking it as the
        object locator made ``find_attributes`` return ``[]`` on filesystems
        where ``Predefined.xml`` happened to sort before the object XML (this is
        a fallback path; real CF dumps use a sibling ``Obj.xml`` and EDT uses
        ``Obj.mdo``, both handled before this branch).
        """
        if not ext_dir.is_dir():
            return None
        for xml in sorted(ext_dir.iterdir(), key=lambda p: p.name):
            if xml.suffix.lower() == ".xml" and xml.name.lower() != "predefined.xml" and xml.is_file():
                return xml
        return None

    def _collect_category(cat: str) -> list[tuple[str, str, str]]:
        results: list[tuple[str, str, str]] = []
        cat_dir = base / cat
        if not cat_dir.is_dir():
            return results

        if cat == "Subsystems":
            _collect_subsystems_recursive(cat_dir, cat, results)
            return results

        seen: set[str] = set()
        for obj_dir in sorted(cat_dir.iterdir(), key=lambda p: p.name):
            if not obj_dir.is_dir():
                continue
            mdo = obj_dir / f"{obj_dir.name}.mdo"
            if mdo.is_file():
                _emit(mdo, cat, obj_dir.name, results)
                seen.add(obj_dir.name)
                continue
            sibling_xml = cat_dir / f"{obj_dir.name}.xml"
            if sibling_xml.is_file():
                _emit(sibling_xml, cat, obj_dir.name, results)
                seen.add(obj_dir.name)
                continue
            ext_xml = _pick_object_metadata_xml(obj_dir / "Ext")
            if ext_xml is not None:
                _emit(ext_xml, cat, obj_dir.name, results)
                seen.add(obj_dir.name)

        for fp in sorted(cat_dir.iterdir(), key=lambda p: p.name):
            if not fp.is_file() or fp.suffix.lower() != ".xml":
                continue
            obj_name = fp.stem
            if obj_name in seen:
                continue
            _emit(fp, cat, obj_name, results)
            seen.add(obj_name)

        return results

    def _collect_subsystems_recursive(
        parent_dir: Path,
        cat: str,
        results: list[tuple[str, str, str]],
    ) -> None:
        seen: set[str] = set()
        for obj_dir in sorted(parent_dir.iterdir(), key=lambda p: p.name):
            if not obj_dir.is_dir():
                continue
            mdo = obj_dir / f"{obj_dir.name}.mdo"
            if mdo.is_file():
                _emit(mdo, cat, obj_dir.name, results)
                seen.add(obj_dir.name)
            else:
                sibling_xml = parent_dir / f"{obj_dir.name}.xml"
                if sibling_xml.is_file():
                    _emit(sibling_xml, cat, obj_dir.name, results)
                    seen.add(obj_dir.name)
                else:
                    ext_xml = _pick_object_metadata_xml(obj_dir / "Ext")
                    if ext_xml is not None:
                        _emit(ext_xml, cat, obj_dir.name, results)
                        seen.add(obj_dir.name)
            nested = obj_dir / "Subsystems"
            if nested.is_dir():
                _collect_subsystems_recursive(nested, cat, results)

        for fp in sorted(parent_dir.iterdir(), key=lambda p: p.name):
            if not fp.is_file() or fp.suffix.lower() != ".xml":
                continue
            obj_name = fp.stem
            if obj_name in seen:
                continue
            _emit(fp, cat, obj_name, results)
            seen.add(obj_name)

    target_cats = categories if categories is not None else _SYNONYM_CATEGORIES
    cats_list = [c for c in target_cats if (base / c).is_dir()]
    if not cats_list:
        return all_results

    workers = _collector_threads()
    if _status is None:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for batch in pool.map(_collect_category, cats_list):
                all_results.extend(batch)
        return all_results

    def _collect_category_status(cat: str) -> tuple[list[tuple[str, str, str]], int]:
        try:
            return _collect_category(cat), 0
        except Exception:
            return [], 1

    failures = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for batch, failed in pool.map(_collect_category_status, cats_list):
            all_results.extend(batch)
            failures += failed
    _status["traversal_failures"] = int(_status.get("traversal_failures", 0)) + failures
    return all_results


def _collect_object_synonyms(
    base_path: str,
    *,
    categories: frozenset[str] | None = None,
    _status: dict | None = None,
) -> list[tuple[str, str, str, str]]:
    """Collect object synonyms from metadata categories.

    When *categories* is ``None`` (default) — all ``_SYNONYM_CATEGORIES`` are scanned.
    When a specific frozenset is passed — only those categories are scanned.

    ``_status`` (v1.34.0) — ПРИВАТНЫЙ optional sink helper-пути; второй обход XML НЕ
    вводится. Кандидат успешен, когда файл прочитан, XML доказанно well-formed и
    domain-parser штатно завершился — ВКЛЮЧАЯ валидный XML без ``<Synonym>``.
    Read/parse failure успехом не считается: иначе «нет строк» и «не смогли
    посмотреть» снова стали бы неразличимы. Builder/delta/direct callers сохраняют
    прежний ``list``-return.

    Returns list of (object_name, category, prefixed_synonym, rel_path).
    """
    from rlm_tools_bsl.bsl_xml_parsers import parse_metadata_xml

    base = Path(base_path)
    all_results: list[tuple[str, str, str, str]] = []

    # Discovery входит в ту же failure-boundary: без sink поздний OSError оборвал бы
    # функцию ДО candidate-workers, и внешний catch заменил бы ранние synonyms пустым
    # списком — то есть выдал бы «не смогли посмотреть» за доказанный ноль.
    candidates = _iter_metadata_xml_files(
        base_path, categories=categories, **({"_status": _status} if _status is not None else {})
    )
    if not candidates:
        return all_results

    def _parse_one_row(entry: tuple[str, str, str]) -> tuple[str, str, str, str] | None:
        """ПРЕЖНИЙ до-релизный контракт: строка либо ``None``. Только этот вариант
        исполняется на builder-пути (`_status is None`)."""
        return _parse_one(entry)[0]

    def _parse_one(entry: tuple[str, str, str]) -> tuple[tuple[str, str, str, str] | None, bool]:
        """Returns ``(row_or_None, processed_ok)``."""
        cat, obj_name, rel = entry
        fp = base / rel
        try:
            content = fp.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return None, False
        try:
            parsed = parse_metadata_xml(content)
        except Exception as exc:
            logger.warning(
                "_collect_object_synonyms: skipping %s due to unexpected parse error: %s: %s",
                fp,
                type(exc).__name__,
                exc,
            )
            return None, False
        if parsed is None:
            # parse_metadata_xml глотает ParseError в None (Finding #5) — сохраняем warning,
            # иначе битый XML тихо пропадёт в `if not parsed` ниже.
            logger.warning(
                "_collect_object_synonyms: skipping malformed XML %s",
                fp,
            )
            return None, False
        if not parsed or parsed.get("error"):
            # Валидный XML без объекта метаданных — успешно обработанный кандидат без строки.
            return None, True
        # v1.47.0: объект без синонима (<Synonym/>) — тоже строка, с пустым синонимом «<Категория>: »:
        # поиск по виду и по техническому имени его находит, наружу синоним — '' (strip_category_prefix).
        # Прежде строки не было, и search_objects не находил такой объект даже по имени.
        prefix = _CATEGORY_RU.get(cat, cat)
        synonym = f"{prefix}: {parsed.get('synonym') or ''}"
        return (obj_name, cat, synonym, rel), True

    workers = _collector_threads()

    if _status is None:
        # BUILDER-ПУТЬ. Рамка релиза запрещает трогать билдер, а не «менять его так,
        # чтобы выход совпал»: одинаковый выход доказывается только тестом, а тест
        # детерминированную перестановку строк пропустить может. Поэтому без sink
        # исполняется ДОСЛОВНО прежний цикл — тот же `pool.map` по тому же
        # `_parse_one_row`, та же проверка, тот же порядок. Sink-ветка ниже —
        # ОТДЕЛЬНАЯ и в билдер не попадает никогда.
        # v1.51.0: в один поток (воркер сборки) — тот же `_parse_one_row` по порядку кандидатов в этом потоке, а их
        # файлы прогреваются на окно вперёд (_WarmAhead): пул из одного потока читал бы их по одному.
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for parsed_row in pool.map(_parse_one_row, candidates):
                    if parsed_row is not None:
                        all_results.append(parsed_row)
        else:
            root = os.fspath(base)
            with _WarmAhead(candidates, lambda entry: os.path.join(root, entry[2])) as warm:
                for parsed_row in map(_parse_one_row, warm):
                    if parsed_row is not None:
                        all_results.append(parsed_row)
        return all_results

    ok_count = 0
    failed_count = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        # Sink агрегируется ТОЛЬКО в родительском цикле pool.map: общих mutable-счётчиков
        # из потоков нет, порядок и старый список строк не меняются.
        for parsed_row, processed_ok in pool.map(_parse_one, candidates):
            if processed_ok:
                ok_count += 1
            else:
                failed_count += 1
            if parsed_row is not None:
                all_results.append(parsed_row)

    _status["candidates"] = int(_status.get("candidates", 0)) + len(candidates)
    _status["ok"] = int(_status.get("ok", 0)) + ok_count
    _status["failed"] = int(_status.get("failed", 0)) + failed_count

    return all_results


# ---------------------------------------------------------------------------
# Prefix detection from index
# ---------------------------------------------------------------------------
_PREFIX_RE = re.compile(r"^([a-z\u0430-\u044f\u0451]+_?)")


def _detect_prefixes(conn: sqlite3.Connection) -> list[str]:
    """Detect custom prefixes from object_name in modules table.

    Uses the same heuristic as bsl_helpers._ensure_prefixes() but runs on
    already-indexed data (no I/O). Returns sorted list of frequent prefixes.
    """
    rows = conn.execute("SELECT DISTINCT object_name FROM modules WHERE object_name IS NOT NULL").fetchall()

    prefix_counts: dict[str, int] = {}
    for row in rows:
        name = row[0]
        if not name or not name[0].islower():
            continue
        m = _PREFIX_RE.match(name)
        if m:
            key = m.group(1).rstrip("_").lower()
            if len(key) >= 2:
                prefix_counts[key] = prefix_counts.get(key, 0) + 1

    # Keep prefixes appearing 3+ times
    frequent = sorted(
        ((k, v) for k, v in prefix_counts.items() if v >= 3),
        key=lambda x: -x[1],
    )
    return [k for k, _ in frequent]


# ---------------------------------------------------------------------------
# Level-8: extension overrides collector
# ---------------------------------------------------------------------------


# v1.47.0: ЕДИНЫЙ INSERT строк перехватов — сборка, полный скан и git-быстрый путь `update` (прежде три копии
# текста; колонки `form_item`/`form_event` — у перехватов из форм расширения, у строк из аннотаций NULL).
_EXTENSION_OVERRIDES_INSERT = (
    "INSERT INTO extension_overrides "
    "(object_name, source_path, source_module_id, target_method, "
    "target_method_line, annotation, extension_name, extension_purpose, "
    "extension_method, extension_root, ext_module_path, ext_line, form_item, form_event) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


class _ExtensionDetection:
    """Детект конфигураций рядом (``detect_extension_context``) — один на операцию (v1.48.0): перехваты и дайджест
    перехватов для снимка берут один результат. Детект перебирает соседние каталоги корня, и второй вызов удваивал
    его цену. Ошибка детекта запоминается и поднимается у каждого потребителя — как у прежнего отдельного вызова."""

    def __init__(self, base_path: str) -> None:
        self._base_path = base_path
        self._lock = threading.Lock()
        self._done = False
        self._context = None
        self._error: Exception | None = None

    def get(self):
        from rlm_tools_bsl.extension_detector import detect_extension_context

        with self._lock:
            if not self._done:
                try:
                    self._context = detect_extension_context(self._base_path)
                except Exception as exc:  # noqa: BLE001 — решает потребитель, как при отдельном вызове
                    self._error = exc
                self._done = True
        if self._error is not None:
            raise self._error
        return self._context


def _collect_extension_overrides(
    base_path: str,
    conn: sqlite3.Connection,
    detection: _ExtensionDetection | None = None,
) -> list[tuple]:
    """Collect extension override data for indexing.

    For MAIN configs: scans nearby extensions, links overrides to source modules.
    For EXTENSION configs: records overrides without source linking.
    Returns list of tuples ready for INSERT into extension_overrides.
    ``detection`` (v1.48.0) — детект операции, общий с дайджестом снимка; без него — свой вызов, как прежде.
    """
    from rlm_tools_bsl.extension_detector import (
        ConfigRole,
        detect_extension_context,
        find_extension_overrides,
    )

    try:
        ext_context = detection.get() if detection is not None else detect_extension_context(base_path)
    except Exception as exc:
        logger.warning("Extension detection failed for %s, overrides skipped: %s", base_path, exc)
        return []

    rows: list[tuple] = []

    def _lookup_source(override: dict) -> tuple[str, int | None, int | None]:
        """Resolve source module and method line from base config index."""
        module_path = override.get("module_path", "")
        object_name = override.get("object_name", "")
        module_type = override.get("module_type", "")
        target_method = override.get("target_method", "")

        source_path = ""
        source_module_id = None
        target_method_line = None

        # Primary lookup by rel_path
        if module_path:
            row = conn.execute(
                "SELECT id, rel_path FROM modules WHERE rel_path = ?",
                (module_path,),
            ).fetchone()
            if row:
                source_module_id = row[0]
                source_path = row[1]

        # Fallback by object_name + module_type
        if source_module_id is None and object_name and module_type:
            row = conn.execute(
                "SELECT id, rel_path FROM modules WHERE object_name = ? AND module_type = ? ORDER BY rel_path LIMIT 1",
                (object_name, module_type),
            ).fetchone()
            if row:
                source_module_id = row[0]
                source_path = row[1]

        # Lookup method line (Python-side case-insensitive for Cyrillic)
        if source_module_id is not None and target_method:
            rows = conn.execute(
                "SELECT name, line FROM methods WHERE module_id = ?",
                (source_module_id,),
            ).fetchall()
            target_lower = target_method.lower()
            for r in rows:
                if r[0].lower() == target_lower:
                    target_method_line = r[1]
                    break

        return source_path, source_module_id, target_method_line

    current = ext_context.current

    if current.role == ConfigRole.MAIN and ext_context.nearby_extensions:
        # Main config: scan each nearby extension. v1.47.0: `main_root` — цель перехвата из формы расширения
        # (callType) — обработчик той же пары (элемент, событие) формы основной конфигурации.
        for ext in ext_context.nearby_extensions:
            try:
                overrides = find_extension_overrides(ext.path, main_root=base_path)
            except Exception as exc:
                logger.warning("Override scan failed for extension %s: %s", ext.path, exc)
                continue
            for ov in overrides:
                source_path, source_module_id, target_method_line = _lookup_source(ov)
                rows.append(
                    (
                        ov.get("object_name", ""),
                        source_path,
                        source_module_id,
                        ov.get("target_method", ""),
                        target_method_line,
                        ov.get("annotation", ""),
                        ext.name,
                        ext.purpose or None,
                        ov.get("extension_method", ""),
                        ext.path,
                        ov.get("module_path", ""),
                        ov.get("line"),
                        ov.get("form_item"),
                        ov.get("form_event"),
                    )
                )

    elif current.role == ConfigRole.EXTENSION:
        # Extension config: record overrides without source linking. v1.47.0: цель перехвата из формы — по
        # основной конфигурации рядом, если она найдена; иначе цель пуста.
        main_root = ext_context.nearby_main.path if ext_context.nearby_main is not None else None
        try:
            overrides = find_extension_overrides(base_path, main_root=main_root)
        except Exception as exc:
            logger.warning("Override scan failed for extension %s: %s", base_path, exc)
            return []
        for ov in overrides:
            rows.append(
                (
                    ov.get("object_name", ""),
                    "",  # source_path
                    None,  # source_module_id
                    ov.get("target_method", ""),
                    None,  # target_method_line
                    ov.get("annotation", ""),
                    current.name,
                    current.purpose or None,
                    ov.get("extension_method", ""),
                    current.path,
                    ov.get("module_path", ""),
                    ov.get("line"),
                    ov.get("form_item"),
                    ov.get("form_event"),
                )
            )

    return rows


# ---------------------------------------------------------------------------
# Form elements collection (v1.6.0)
# ---------------------------------------------------------------------------


# v1.47.0: виды ссылок из форм — строки `metadata_references`, которые пишет шаг `form_elements` (тем же разбором
# формы). Их инвалидация — вместе с `form_elements`: на изменении любой формы строки этих видов пересобираются
# целиком, а DELETE точечного обновления объекта и bulk-fallback по категории их НЕ трогают (`AND ref_kind NOT IN`).
# Не путать с `bsl_xml_parsers._FORM_REF_KINDS` — там виды ссылок описателя НА формы (`default_object_form`, …).
_FORM_SOURCE_REF_KINDS: frozenset[str] = frozenset({"form_attribute_type", "form_main_table", "form_query"})
_FORM_SOURCE_REF_KINDS_SQL = "(" + ", ".join(f"'{k}'" for k in sorted(_FORM_SOURCE_REF_KINDS)) + ")"


def _query_text_refs(text: str) -> list[str]:
    """Объекты, названные в тексте запроса динамического списка формы (v1.47.0) — канонические ``ref_object``.

    Путь ``<Вид>.X[.…]`` (`_CODE_PATH_RE`) с головой из `_CODE_QUERY_COLLECTIONS` — единственное число RU/EN, те же
    правила, что у вида ``query`` в коде (`_extract_code_usages`); комментарии и строковые литералы запроса погашены
    маской (`mask_comments_and_strings`). Порядок первой встречи, без повторов."""
    out: list[str] = []
    seen: set[str] = set()
    for line in mask_comments_and_strings((text or "").splitlines()):
        if "." not in line:
            continue
        for pm in _CODE_PATH_RE.finditer(line):
            query_canon = _CODE_QUERY_COLLECTIONS.get(pm.group(1).lower())
            if query_canon:
                ref = query_canon + pm.group(2)
                if ref not in seen:
                    seen.add(ref)
                    out.append(ref)
    return out


def _replace_form_refs(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """Строки видов форм (`_FORM_SOURCE_REF_KINDS`) в `metadata_references` — целиком заново (v1.47.0).

    Один путь записи для сборки, полного скана и git-пути: DELETE по видам форм и вставка. Таблицы нет (индекс
    без метаданных) — ничего не делает."""
    try:
        conn.execute(
            f"DELETE FROM metadata_references WHERE ref_kind IN {_FORM_SOURCE_REF_KINDS_SQL}"  # noqa: S608
        )
        if rows:
            conn.executemany(
                "INSERT INTO metadata_references "
                "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
    except sqlite3.OperationalError:
        pass


# ---------------------------------------------------------------------------
# v1.50.0 (П7, У2, У9, Д10): запросы макетов СКД — вид `template_query`, собственный шаг записи
# ---------------------------------------------------------------------------
# Строки видов, которые пишет СОБСТВЕННЫЙ шаг (формы — шаг `form_elements`, запросы СКД — шаг макетов): DELETE
# точечного пути и bulk-fallback по категории их не трогает — правка описателя владельца не стирает ссылок его форм и
# макетов.
_TEMPLATE_QUERY_REF_KIND = "template_query"
_SEPARATE_STEP_REF_KINDS: frozenset[str] = _FORM_SOURCE_REF_KINDS | {_TEMPLATE_QUERY_REF_KIND}
_SEPARATE_STEP_REF_KINDS_SQL = "(" + ", ".join(f"'{k}'" for k in sorted(_SEPARATE_STEP_REF_KINDS)) + ")"
# Тип макета в описателе CF (`<Владелец>/Templates/<Макет>.xml`, `CommonTemplates/<Макет>.xml`). Свойство стоит в
# начале описателя (после имени, синонима и комментария): читается голова файла, остаток — только если узла в ней нет.
_DCS_TEMPLATE_TYPE_RE = re.compile(rb"<TemplateType>\s*DataCompositionSchema\s*</TemplateType>")
_DESCRIPTOR_HEAD_BYTES = 4096
_XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"


def _dcs_descriptor(path: Path | str) -> bool:
    """Описатель макета CF объявляет схему компоновки данных (``<TemplateType>DataCompositionSchema</TemplateType>``)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(_DESCRIPTOR_HEAD_BYTES)
            if _DCS_TEMPLATE_TYPE_RE.search(head):
                return True
            if b"</TemplateType>" in head or len(head) < _DESCRIPTOR_HEAD_BYTES:
                return False
            return bool(_DCS_TEMPLATE_TYPE_RE.search(head + fh.read()))
    except OSError:
        return False


def _template_entry(tdir: Path, category: str, owner: str, name: str) -> tuple[str, str, str, Path] | None:
    """Макет СКД ``name`` в каталоге макетов ``tdir`` по правилу У9 либо ``None``: CF — описатель ``<Макет>.xml`` с
    типом ``DataCompositionSchema`` и содержимое ``<Макет>/Ext/Template.xml``; EDT — файл ``<Макет>/Template.dcs`` (имя
    файла и есть признак). ``owner`` пуст у общего макета — объектом строки служит сам макет."""
    descriptor = tdir / f"{name}.xml"
    if descriptor.is_file():
        content = tdir / name / "Ext" / "Template.xml"
        if _dcs_descriptor(descriptor) and content.is_file():
            return category, owner or name, name, content
        return None
    dcs = tdir / name / "Template.dcs"
    if dcs.is_file():
        return category, owner or name, name, dcs
    return None


def _template_dir_listing(tdir: Path | str) -> tuple[set[str], set[str]] | None:
    """Один листинг каталога макетов: имена описателей ``<Имя>.xml`` (без расширения) и каталогов; не прочитан —
    ``None``."""
    try:
        with os.scandir(tdir) as it:
            entries = list(it)
    except OSError:
        return None
    descriptors: set[str] = set()
    dirs: set[str] = set()
    for entry in entries:
        try:
            if entry.is_dir():
                dirs.add(entry.name)
            elif entry.name.lower().endswith(".xml") and entry.is_file():
                descriptors.add(entry.name[:-4])
        except OSError:
            continue
    return descriptors, dirs


_UNLISTED = object()  # `_template_dir_entries` листает каталог сам


def _template_dir_entries(
    tdir: Path, category: str, owner: str, listing: object = _UNLISTED
) -> list[tuple[str, str, str, Path]]:
    """Макеты СКД каталога макетов (``<Владелец>/Templates`` либо ``CommonTemplates``) в порядке имени — то же правило,
    что ``_template_entry``, по одному листингу каталога (без повторных проверок существования описателя). ``listing``
    — уже снятый листинг ``_template_dir_listing`` (его же берёт прогрев задачи сборки)."""
    if listing is _UNLISTED:
        listing = _template_dir_listing(tdir)
    if listing is None:
        return []
    descriptors, dirs = listing
    out: list[tuple[str, str, str, Path]] = []
    root = os.fspath(tdir)
    for name in sorted(descriptors | dirs):
        if name in descriptors:
            if name in dirs and _dcs_descriptor(os.path.join(root, f"{name}.xml")):
                content = os.path.join(root, name, "Ext", "Template.xml")
                if os.path.isfile(content):
                    out.append((category, owner or name, name, Path(content)))
            continue
        dcs = os.path.join(root, name, "Template.dcs")
        if os.path.isfile(dcs):
            out.append((category, owner or name, name, Path(dcs)))
    return out


def _template_descriptors_read(tdir: Path | str, listing: tuple[set[str], set[str]] | None) -> list[str]:
    """Описатели, которые читает ``_template_dir_entries`` по листингу ``listing`` каталога макетов (тип макета), в
    порядке чтения: у имени есть и ``<Имя>.xml``, и каталог ``<Имя>``. Для прогрева задачи ``template_queries``."""
    if listing is None:
        return []
    descriptors, dirs = listing
    root = os.fspath(tdir)
    return [os.path.join(root, f"{name}.xml") for name in sorted(descriptors & dirs)]


def _template_dirs(base: Path) -> list[tuple[Path, str, str]]:
    """Каталоги макетов конфигурации в порядке обнаружения ``_template_query_files``: ``(каталог, категория владельца,
    владелец)`` — ``CommonTemplates`` (владельца нет) и ``<Категория>/<Объект>/Templates``."""
    out: list[tuple[Path, str, str]] = []
    try:
        with os.scandir(base) as it:
            categories = sorted(entry.name for entry in it if entry.is_dir())
    except OSError:
        return out
    for category in categories:
        cat_dir = base / category
        if category == "CommonTemplates":
            out.append((cat_dir, category, ""))
            continue
        try:
            with os.scandir(cat_dir) as it:
                objects = sorted(entry.name for entry in it if entry.is_dir())
        except OSError:
            continue
        cat_root = os.fspath(cat_dir)
        for obj in objects:
            tdir = os.path.join(cat_root, obj, "Templates")
            if os.path.isdir(tdir):
                out.append((Path(tdir), category, obj))
    return out


def _template_query_files(base: Path) -> list[tuple[str, str, str, Path]]:
    """Макеты СКД конфигурации ``(категория владельца, объект, макет, файл содержимого)`` — правило У9 у макетов
    объектов любой категории (``<Категория>/<Объект>/Templates/``) и общих (``CommonTemplates/``, категория —
    ``CommonTemplates``, объект — сам макет). Категории не перечисляются поимённо, как у ``_collect_templates``."""
    out: list[tuple[str, str, str, Path]] = []
    for tdir, category, owner in _template_dirs(base):
        out.extend(_template_dir_entries(tdir, category, owner))
    return out


def _dcs_query_texts(path: Path) -> list[str] | None:
    """Тексты ``<query>`` всех наборов-запросов схемы (узел с ``xsi:type`` ``DataSetQuery`` на любой глубине — и
    ``<item>`` внутри ``DataSetUnion``), сущности XML раскрыты. Разбор — деревом файла, обход — в C (``iter``): так
    вдвое дешевле потокового разбора с проходом каждого узла в Python (крупнейшая схема корпуса — 3 МБ). Битый или
    нечитаемый файл — ``None`` и предупреждение в журнал."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError, LookupError, ValueError) as exc:
        # Разбор байтами доверяет кодировке из объявления XML: неизвестное имя кодека — `LookupError`, многобайтовая
        # кодировка — `ValueError` («multi-byte encodings are not supported»), сбой декодирования — `UnicodeError`
        # (подкласс `ValueError`). Битый файл — пропуск, а не сбой всей сборки.
        logger.warning("template queries: skipping malformed %s: %s", path, exc)
        return None
    texts: list[str] = []
    for el in root.iter():
        if el.get(_XSI_TYPE, "").rsplit(":", 1)[-1] != "DataSetQuery":
            continue
        for child in el:
            if child.tag.rsplit("}", 1)[-1] == "query":
                texts.append(child.text or "")
    return texts


def _template_query_rows(base: Path, files: Iterable[tuple[str, str, str, Path]]) -> list[tuple]:
    """Строки ``metadata_references`` вида ``template_query`` (У2): объекты текстов запросов — тем же разбором, что
    у ``form_query`` (``_query_text_refs``: комментарии и литералы погашены, путь ``<Вид>.X`` RU/EN), цель —
    ``canonicalize_object_ref``; одна строка на макет и объект по всем запросам макета — ключ
    ``(used_in, ref_object.lower())``, первое написание; ``used_in`` — ``<Тип>.<Объект>.Template.<Макет>.Query`` (у
    общего макета — ``CommonTemplate.<Имя>.Query``), ``path`` — файл содержимого, ``line=None``."""
    from rlm_tools_bsl.bsl_xml_parsers import OBJECT_KIND_HEADS, canonicalize_object_ref

    rows: list[tuple] = []
    for category, obj, name, path in files:
        texts = _dcs_query_texts(path)
        if texts is None:
            continue
        if category == "CommonTemplates":
            source, used_in = name, f"CommonTemplate.{name}.Query"
        else:
            source, used_in = obj, f"{OBJECT_KIND_HEADS.get(category, category)}.{obj}.Template.{name}.Query"
        rel = path.relative_to(base).as_posix()
        seen: set[str] = set()
        for text in texts:
            for ref in _query_text_refs(text):
                canon = canonicalize_object_ref(ref)
                if canon and canon.lower() not in seen:
                    seen.add(canon.lower())
                    rows.append((source, category, canon, _TEMPLATE_QUERY_REF_KIND, used_in, rel, None))
    return rows


def _collect_template_queries(base_path: str) -> list[tuple]:
    """Коллектор домена запросов СКД (задача пула ``template_queries``): обнаружение и разбор. v1.51.0: в задаче
    сборки (``_warm_enabled``) на окно вперёд прогреваются сначала описатели макетов, которые читает обнаружение (тип
    макета выгрузки Конфигуратора), затем файлы содержимого найденных макетов СКД; обнаружение и разбор — прежние."""
    base = Path(base_path)
    if not _warm_enabled():
        return _template_query_rows(base, _template_query_files(base))
    # Тот же обход, что `_template_query_files`, но листинг каждого каталога макетов снимается один раз — его берут и
    # обнаружение (`_template_dir_entries`), и прогрев описателей (`_template_descriptors_read`).
    dirs = [(tdir, category, owner, _template_dir_listing(tdir)) for tdir, category, owner in _template_dirs(base)]
    files: list[tuple[str, str, str, Path]] = []
    with _WarmAhead(dirs, lambda d: _template_descriptors_read(d[0], d[3])) as warm:
        for tdir, category, owner, listing in warm:
            files.extend(_template_dir_entries(tdir, category, owner, listing))
    with _WarmAhead(files, operator.itemgetter(3)) as warm:
        return _template_query_rows(base, warm)


def _replace_template_query_refs(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """Строки вида ``template_query`` — целиком заново (DELETE вида и вставка): один путь записи у сборки и полного
    скана. Таблицы нет (индекс без метаданных) — ничего не делает."""
    try:
        conn.execute("DELETE FROM metadata_references WHERE ref_kind = ?", (_TEMPLATE_QUERY_REF_KIND,))
        if rows:
            _insert_ref_rows(conn, rows)
    except sqlite3.OperationalError:
        pass


def _template_query_ref_rows(conn: sqlite3.Connection) -> list[tuple]:
    """Строки вида ``template_query`` — сохранить на время перезаписи ссылок описателей (полный скан при неизменном
    домене запросов, как ``_form_ref_rows`` у форм)."""
    try:
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT source_object, source_category, ref_object, ref_kind, used_in, path, line "
                "FROM metadata_references WHERE ref_kind = ?",
                (_TEMPLATE_QUERY_REF_KIND,),
            )
        ]
    except sqlite3.OperationalError:
        return []


def _recount_object_meta(conn: sqlite3.Connection) -> None:
    """v1.50.0 (П11, Д11): ``object_attributes_count``/``predefined_items_count`` — ``COUNT(*)`` своих таблиц (таблица
    есть); зовёт git-путь после ветки метаданных."""
    for key, table in (
        ("object_attributes_count", "object_attributes"),
        ("predefined_items_count", "predefined_items"),
    ):
        try:
            count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
        except sqlite3.OperationalError:
            continue
        conn.execute("INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)", (key, str(count)))


def _template_query_trigger(rel: str) -> bool:
    """Путь git-дельты, который касается домена запросов СКД: ``.dcs`` и ``.xml`` под ``<Категория>/<Объект>/Templates/``
    или ``CommonTemplates/``. Описатель владельца EDT (``.mdo``) триггером не служит: макет EDT обнаруживается по файлу
    ``Template.dcs``, и его появление, удаление, переименование и смена типа видны как изменение пути ``.dcs``."""
    low = rel.lower()
    if low.endswith(".dcs"):
        return True
    if not low.endswith(".xml"):
        return False
    parts = rel.split("/")
    return parts[0] == "CommonTemplates" or (len(parts) > 3 and parts[2] == "Templates")


def _template_key(rel: str) -> tuple[str, str, str] | None:
    """``(категория, владелец, макет)`` пути домена по правилу У9 (у общего макета владелец пуст) либо ``None`` — путь
    вне правила (иная глубина или имя файла)."""
    parts = rel.split("/")
    if parts[0] == "CommonTemplates":
        head, tail = ("CommonTemplates", ""), parts[1:]
    elif len(parts) > 3 and parts[2] == "Templates":
        head, tail = (parts[0], parts[1]), parts[3:]
    else:
        return None
    if len(tail) == 1 and tail[0].lower().endswith(".xml"):
        return (*head, tail[0][:-4])
    if len(tail) == 3 and tail[1] == "Ext" and tail[2] == "Template.xml":
        return (*head, tail[0])
    if len(tail) == 2 and tail[1] == "Template.dcs":
        return (*head, tail[0])
    return None


def _template_prefix(category: str, owner: str) -> str:
    """Каталог макетов ключа ``_template_key`` относительно корня конфигурации."""
    return "CommonTemplates" if category == "CommonTemplates" else f"{category}/{owner}/Templates"


def _template_spelled_differently(base: Path, key: tuple[str, str, str], listing: dict[Path, set[str] | None]) -> bool:
    """Владелец или макет ключа ``(категория, владелец, макет)`` есть на диске только в другом регистре."""
    category, owner, name = key
    if category != "CommonTemplates":
        spelled = _spelling(base / category, owner, listing)
        if spelled != "exact":
            return spelled == "case"
    return _spelling(base / _template_prefix(category, owner), name, listing) == "case"


def _template_rows_spelled_differently(conn: sqlite3.Connection, base: Path, keys: set[tuple[str, str, str]]) -> bool:
    """Выборочный ход по дельте строк ``template_query`` не сойдётся со сборкой — нужен пересчёт домена целиком (как у
    шага форм: ``_form_dirs_from_delta``, ``_form_rows_spelled_differently``). Владелец или макет переименован только
    регистром: на регистронезависимой ФС путь со старым написанием открывает тот же файл, и выборочный ход записал бы
    строки обоих написаний, а обнаружение сборки берёт написание из листинга диска. Сверяются ключи дельты и строки
    вида в индексе (Git с ``core.ignorecase`` смену регистра латиницы не видит); строка вне правила обнаружения или со
    старым написанием пути из дельты — тоже ``True``."""
    listing: dict[Path, set[str] | None] = {}
    if any(_template_spelled_differently(base, key, listing) for key in keys):
        return True
    exact = {
        f"{_template_prefix(category, owner)}/{name}/{tail}"
        for category, owner, name in keys
        for tail in ("Ext/Template.xml", "Template.dcs")
    }
    folded = {path.casefold() for path in exact}
    try:
        indexed = [
            path
            for (path,) in conn.execute(
                "SELECT DISTINCT path FROM metadata_references WHERE ref_kind = ?", (_TEMPLATE_QUERY_REF_KIND,)
            )
        ]
    except sqlite3.OperationalError:
        return False
    for path in indexed:
        if path not in exact and path.casefold() in folded:
            return True
        key = _template_key(path)
        if key is None or _template_spelled_differently(base, key, listing):
            return True
    return False


def _refresh_template_queries(conn: sqlite3.Connection, base_path: str, paths: set[str]) -> None:
    """git-путь: строки вида ``template_query`` затронутых макетов — по ``path`` (оба возможных файла содержимого) и
    заново по правилу У9; путь вне правила и написание, расходящееся с диском (смена регистра владельца или макета,
    ``_template_rows_spelled_differently``), — пересчёт домена целиком."""
    base = Path(base_path)
    keys: set[tuple[str, str, str]] = set()
    for rel in paths:
        key = _template_key(rel)
        if key is None:
            _replace_template_query_refs(conn, _collect_template_queries(base_path))
            return
        keys.add(key)
    if _template_rows_spelled_differently(conn, base, keys):
        _replace_template_query_refs(conn, _collect_template_queries(base_path))
        return
    for category, owner, name in sorted(keys):
        tdir = base / _template_prefix(category, owner)
        prefix = _template_prefix(category, owner)
        try:
            conn.execute(
                "DELETE FROM metadata_references WHERE ref_kind = ? AND path IN (?, ?)",
                (_TEMPLATE_QUERY_REF_KIND, f"{prefix}/{name}/Ext/Template.xml", f"{prefix}/{name}/Template.dcs"),
            )
        except sqlite3.OperationalError:
            return
        item = _template_entry(tdir, category, owner, name)
        if item is not None:
            rows = _template_query_rows(base, [item])
            if rows:
                _insert_ref_rows(conn, rows)


def _form_files(base: Path) -> list[tuple[str, str, str, Path]]:
    """Формы конфигурации ``(категория, объект, форма, путь)``: ``<Категория>/<Объект>/Forms/<Форма>/`` и
    ``CommonForms/<Форма>/``; в каталоге формы канонический файл — ``Form.form`` (EDT), иначе ``Ext/Form.xml``
    (CF)."""
    from rlm_tools_bsl.format_detector import METADATA_CATEGORIES

    form_files: list[tuple[str, str, str, Path]] = []  # (category, object_name, form_name, path)

    # Discover forms in standard categories
    for cat in METADATA_CATEGORIES:
        cat_dir = base / cat
        if not cat_dir.is_dir():
            continue
        for obj_dir in cat_dir.iterdir():
            if not obj_dir.is_dir():
                continue
            forms_dir = obj_dir / "Forms"
            if not forms_dir.is_dir():
                continue
            for form_dir in forms_dir.iterdir():
                if not form_dir.is_dir():
                    continue
                # EDT: Form.form
                ff = form_dir / "Form.form"
                if ff.is_file():
                    form_files.append((cat, obj_dir.name, form_dir.name, ff))
                    continue
                # CF: Ext/Form.xml
                ff = form_dir / "Ext" / "Form.xml"
                if ff.is_file():
                    form_files.append((cat, obj_dir.name, form_dir.name, ff))

    # CommonForms (separate path structure)
    cf_dir = base / "CommonForms"
    if cf_dir.is_dir():
        for form_dir in cf_dir.iterdir():
            if not form_dir.is_dir():
                continue
            # EDT: Form.form (no intermediate Forms/)
            ff = form_dir / "Form.form"
            if ff.is_file():
                form_files.append(("CommonForms", form_dir.name, form_dir.name, ff))
                continue
            # CF: Ext/Form.xml
            ff = form_dir / "Ext" / "Form.xml"
            if ff.is_file():
                form_files.append(("CommonForms", form_dir.name, form_dir.name, ff))

    return form_files


def _form_rows(base: Path, item: tuple[str, str, str, Path]) -> tuple[list[tuple], list[tuple]]:
    """Строки ``form_elements`` и ссылки видов форм ОДНОЙ формы — один разбор корня (``_parse_form_root``).
    ``item`` — ``(категория, объект, форма, путь)`` прежнего обнаружения (``_form_files``)."""
    from rlm_tools_bsl.bsl_xml_parsers import (
        _parse_form_cf,
        _parse_form_edt,
        _parse_form_root,
        parse_form_type_refs,
    )

    cat, obj_name, frm_name, fpath = item
    try:
        content = fpath.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return [], []
    form_root = _parse_form_root(content)
    if form_root is None:
        return [], []
    root, fmt = form_root
    parsed = _parse_form_edt(root) if fmt == "edt" else _parse_form_cf(root)
    rel = fpath.relative_to(base).as_posix()
    used_in_root = (
        f"CommonForm.{frm_name}"
        if cat == "CommonForms"
        else f"{_CATEGORY_TO_TYPE_PREFIX.get(cat, cat)}.{obj_name}.Form.{frm_name}"
    )
    type_refs, query_texts = parse_form_type_refs(root, fmt)
    ref_rows: list[tuple] = [
        (obj_name, cat, r["ref_object"], r["kind"], f"{used_in_root}.{r['used_in_suffix']}", rel, None)
        for r in type_refs
    ]
    for suffix, text in query_texts:
        for ref in _query_text_refs(text):
            ref_rows.append((obj_name, cat, ref, "form_query", f"{used_in_root}.{suffix}", rel, None))
    rows: list[tuple] = []
    for h in parsed.get("handlers", []):
        rows.append(
            (
                obj_name,
                cat,
                frm_name,
                "handler",
                h.get("scope", ""),
                h.get("element", ""),
                h.get("element_type", ""),
                h.get("event", ""),
                h.get("handler", ""),
                h.get("data_path", ""),
                "",
                0,
                "",
                rel,
            )
        )
    for c in parsed.get("commands", []):
        rows.append(
            (
                obj_name,
                cat,
                frm_name,
                "command",
                "",
                c.get("name", ""),
                "",
                "",
                c.get("action", ""),
                "",
                "",
                0,
                "",
                rel,
            )
        )
    for a in parsed.get("attributes", []):
        # v1.33.0: parse_form_xml отдаёт types СПИСКОМ. Колонка element_type — TEXT,
        # и передача списка дала бы sqlite3.InterfaceError на первой же форме.
        # Формат хранения НЕ меняется (v14 и v15 идентичны): ", ".join — и он же
        # единственный источник истины, дублировать types в extra_json не надо
        # (замер: 455 912 XML-узлов типов, значений со встроенной запятой — 0).
        types_list = a.get("types") or []
        if isinstance(types_list, str):  # толерантность к старому shape
            types_list = [t.strip() for t in types_list.split(",") if t.strip()]
        qt = a.get("query_text", "")
        extra = json.dumps({"query_text": qt}, ensure_ascii=False) if qt else ""
        rows.append(
            (
                obj_name,
                cat,
                frm_name,
                "attribute",
                "",
                a.get("name", ""),
                ", ".join(types_list),
                "",
                "",
                "",
                a.get("main_table", ""),
                1 if a.get("main") else 0,
                extra,
                rel,
            )
        )
    return rows, ref_rows


def _collect_form_elements(base_path: str) -> tuple[list[tuple], list[tuple]]:
    """Collect form elements (handlers, commands, attributes) from all forms.

    Returns ``(form_elements rows, metadata_references rows)``. Первые — для INSERT в form_elements:
    (object_name, category, form_name, kind, scope, element_name, element_type,
     event, handler, data_path, main_table, attribute_is_main, extra_json, file).

    v1.47.0: вторые — ссылки формы видов `_FORM_SOURCE_REF_KINDS` (`parse_form_type_refs` и `_query_text_refs` по тому
    же корню, что разбор элементов: один ``ET.fromstring`` на форму):
    ``(владелец, категория владельца, ref_object, kind, "<Тип>.<Объект>.Form.<Ф>.<суффикс>", путь формы, None)``;
    у общей формы ``used_in`` — ``CommonForm.<Ф>.<суффикс>``, категория ``CommonForms``.
    """
    base = Path(base_path)
    form_files = _form_files(base)
    if not form_files:
        return [], []

    all_results: list[tuple] = []
    all_refs: list[tuple] = []
    if len(form_files) > 1:
        workers = _collector_threads()
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for batch, refs_batch in pool.map(functools.partial(_form_rows, base), form_files):
                    all_results.extend(batch)
                    all_refs.extend(refs_batch)
        else:
            # v1.51.0: один поток (воркер сборки) — разбор по порядку в этом потоке, файлы форм прогреваются на окно
            # вперёд (_WarmAhead): своего пула потоков, который читал бы их параллельно, здесь нет.
            with _WarmAhead(form_files, operator.itemgetter(3)) as warm:
                for batch, refs_batch in map(functools.partial(_form_rows, base), warm):
                    all_results.extend(batch)
                    all_refs.extend(refs_batch)
    elif form_files:
        batch, refs_batch = _form_rows(base, form_files[0])
        all_results.extend(batch)
        all_refs.extend(refs_batch)

    return all_results, all_refs


# v1.48.0: выборочные формы Git-пути. Пути, которые находит прежнее обнаружение (`_form_files`), — дословно его
# правила: регистр букв, литералы `Forms`, `Ext`, `Form.xml`, `Form.form`, глубина.
_FORM_DELTA_RE = re.compile(r"^(?P<cat>[^/]+)/(?P<obj>[^/]+)/Forms/(?P<form>[^/]+)/(?:Form\.form|Ext/Form\.xml)$")
_COMMON_FORM_DELTA_RE = re.compile(r"^CommonForms/(?P<form>[^/]+)/(?:Form\.form|Ext/Form\.xml)$")


def _spelling(directory: Path, name: str, cache: dict[Path, set[str] | None]) -> str:
    """Запись ``name`` в каталоге: ``exact`` — с ТОЧНО таким написанием; ``absent`` — нет ни в каком регистре (или
    нет каталога: объект удалён); ``case`` — есть только в другом регистре."""
    if directory not in cache:
        try:
            cache[directory] = set(os.listdir(directory))
        except OSError:
            cache[directory] = None
    names = cache[directory]
    if names is None:
        return "absent"
    if name in names:
        return "exact"
    folded = name.casefold()
    return "case" if any(n.casefold() == folded for n in names) else "absent"


def _form_dirs_from_delta(paths: Iterable[str], base_path: str) -> list[tuple[str, str, str, str]] | None:
    """Каталоги форм, затронутые путями Git-дельты: ``(категория, объект, форма, каталог)`` в форме прежнего
    обнаружения. Путь формы, которого прежнее обнаружение не знает (иное имя файла, глубина, регистр), или каталог,
    чьё написание на диске отличается от пути дельты, — ``None``: прежний полный проход."""
    from rlm_tools_bsl.format_detector import METADATA_CATEGORIES

    base = Path(base_path)
    listing: dict[Path, set[str] | None] = {}
    found: dict[str, tuple[str, str, str, str]] = {}
    for path in paths:
        common = _COMMON_FORM_DELTA_RE.match(path)
        if common is not None:
            form = common["form"]
            key = ("CommonForms", form, form, f"CommonForms/{form}")
            spelled = _spelling(base / "CommonForms", form, listing)
        else:
            m = _FORM_DELTA_RE.match(path)
            if m is None or m["cat"] not in METADATA_CATEGORIES:
                return None
            cat, obj, form = m["cat"], m["obj"], m["form"]
            key = (cat, obj, form, f"{cat}/{obj}/Forms/{form}")
            spelled = _spelling(base / cat, obj, listing)
            if spelled == "exact":
                spelled = _spelling(base / cat / obj / "Forms", form, listing)
        if spelled == "case":
            return None
        found[key[3]] = key
    return [found[d] for d in sorted(found)]


def _form_rows_spelled_differently(
    conn: sqlite3.Connection, base_path: str, form_dirs: list[tuple[str, str, str, str]]
) -> bool:
    """Строки форм записаны в индексе с написанием пути, которого прежний полный проход уже не дал бы: каталог объекта
    или формы переименован только регистром между операциями (Git с ``core.ignorecase`` смену регистра латиницы не
    видит). Прежнее обнаружение (``_form_files``) берёт оба этих звена из листинга диска, остальные — литералами:
    у каждой проиндексированной формы они сверяются с листингом родителя; строки формы из дельты, которой на диске нет,
    — с путём дельты без учёта регистра. Путь вне прежних правил обнаружения — тоже ``True``: нужен прежний полный
    проход."""
    base = Path(base_path)
    listing: dict[Path, set[str] | None] = {}
    exact = {path for *_, form_dir in form_dirs for path in (f"{form_dir}/Form.form", f"{form_dir}/Ext/Form.xml")}
    folded = {path.casefold() for path in exact}
    paths = {path for (path,) in conn.execute("SELECT DISTINCT file FROM form_elements")}
    paths.update(
        path
        for (path,) in conn.execute(
            f"SELECT DISTINCT path FROM metadata_references WHERE ref_kind IN {_FORM_SOURCE_REF_KINDS_SQL}"  # noqa: S608
        )
    )
    for path in paths:
        if path not in exact and path.casefold() in folded:
            return True
        common = _COMMON_FORM_DELTA_RE.match(path)
        if common is not None:
            spelled = _spelling(base / "CommonForms", common["form"], listing)
        else:
            m = _FORM_DELTA_RE.match(path)
            if m is None:
                return True
            spelled = _spelling(base / m["cat"], m["obj"], listing)
            if spelled == "exact":
                spelled = _spelling(base / m["cat"] / m["obj"] / "Forms", m["form"], listing)
        if spelled == "case":
            return True
    return False


def _tables_exist(conn: sqlite3.Connection, names: tuple[str, ...]) -> bool:
    """Все таблицы ``names`` есть в схеме индекса."""
    placeholders = ",".join("?" * len(names))
    found = conn.execute(
        f"SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",  # noqa: S608
        names,
    ).fetchone()[0]
    return found == len(names)


def _refresh_form_dirs(conn: sqlite3.Connection, base_path: str, form_dirs: list[tuple[str, str, str, str]]) -> int:
    """Перечитать ровно эти каталоги форм: строки ``form_elements`` и ссылки видов форм с путём любого из двух
    файлов каталога удаляются (и у удалённой формы), канонический файл — прежним правилом (``Form.form``, иначе
    ``Ext/Form.xml``). Возвращает число разобранных форм."""
    base = Path(base_path)
    rows: list[tuple] = []
    refs: list[tuple] = []
    parsed = 0
    for cat, obj, form, form_dir in form_dirs:
        candidates = (f"{form_dir}/Form.form", f"{form_dir}/Ext/Form.xml")
        conn.execute("DELETE FROM form_elements WHERE file IN (?, ?)", candidates)
        conn.execute(
            f"DELETE FROM metadata_references WHERE path IN (?, ?) AND ref_kind IN {_FORM_SOURCE_REF_KINDS_SQL}",  # noqa: S608
            candidates,
        )
        for rel in candidates:
            path = base / rel
            if path.is_file():
                form_rows, form_refs = _form_rows(base, (cat, obj, form, path))
                rows.extend(form_rows)
                refs.extend(form_refs)
                parsed += 1
                break
    if rows:
        conn.executemany(_FORM_ELEMENTS_INSERT, rows)
    if refs:
        conn.executemany(
            "INSERT INTO metadata_references "
            "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            refs,
        )
    return parsed


_FORM_ELEMENTS_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS form_elements ("
    "id INTEGER PRIMARY KEY, "
    "object_name TEXT NOT NULL, "
    "category TEXT NOT NULL, "
    "form_name TEXT NOT NULL, "
    "kind TEXT NOT NULL, "
    "scope TEXT NOT NULL DEFAULT '', "
    "element_name TEXT NOT NULL DEFAULT '', "
    "element_type TEXT NOT NULL DEFAULT '', "
    "event TEXT NOT NULL DEFAULT '', "
    "handler TEXT NOT NULL DEFAULT '', "
    "data_path TEXT NOT NULL DEFAULT '', "
    "main_table TEXT NOT NULL DEFAULT '', "
    "attribute_is_main INTEGER DEFAULT 0, "
    "extra_json TEXT NOT NULL DEFAULT '', "
    "file TEXT NOT NULL);\n"
    "CREATE INDEX IF NOT EXISTS idx_fe_object ON form_elements(object_name COLLATE NOCASE);\n"
    "CREATE INDEX IF NOT EXISTS idx_fe_object_form ON form_elements(object_name, form_name);\n"
    "CREATE INDEX IF NOT EXISTS idx_fe_handler ON form_elements(handler COLLATE NOCASE);\n"
    "CREATE INDEX IF NOT EXISTS idx_fe_kind ON form_elements(kind);\n"
)

_FORM_ELEMENTS_INSERT = (
    "INSERT INTO form_elements "
    "(object_name, category, form_name, kind, scope, element_name, element_type, "
    "event, handler, data_path, main_table, attribute_is_main, extra_json, file) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


# ---------------------------------------------------------------------------
# v1.51.0: прогрев на окно вперёд в задачах сборки (холодный кеш файлов)
# ---------------------------------------------------------------------------
# Первое открытие файла после загрузки ОС или обновления сигнатур (проверка при доступе) ждёт проверки — ~12 мс против
# ~0,1 мс повторного. Кеш проверки общий для процессов, но вытесняется объёмом: прочитанное задолго до использования к
# сборщику не доживает. Поэтому задача сборки греет СВОИ файлы и рядом с позицией разбора: потоки открывают и закрывают
# файлы её списка на окно вперёд (проверка идёт на открытии, чтение для прогрева не нужно), а разбор идёт в один поток,
# как прежде, — тем же кодом, в том же порядке. Включён в воркере сборки и в координаторе крупной выгрузки в
# последовательном режиме (признак потока `_large_sequential_warm`); иначе — пустая операция без потоков.
_WARM_WINDOW = 64
_WARM_THREADS = 8
_WARM_WAKE_BATCH = 16  # на столько элементов сдвинулось окно — будится ждущий поток прогрева
_WARM_CLAIM = 4  # элементов за один захват условия потоком прогрева
# Только чтение; без ожидания на FIFO, даже если бы он подменил обычный файл между stat и open. Дескриптор не
# наследуется процессами пула (PEP 446).
_WARM_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
_warm_state = threading.local()


@contextlib.contextmanager
def _large_sequential_warm() -> Iterator[None]:
    """Признак координатора на время операции над крупной выгрузкой: задачи пула, которые исполняются в ЭТОМ потоке
    (последовательный режим — ``RLM_INDEX_WORKERS=1``, frozen-сборка, бюджет процессов занят другой операцией,
    процессы не запустились), прогревают свои файлы, как в воркере. Признак — у потока: две операции в одной службе
    друг у друга его не видят."""
    previous = getattr(_warm_state, "large_sequential", False)
    _warm_state.large_sequential = True
    try:
        yield
    finally:
        _warm_state.large_sequential = previous


def _warm_enabled() -> bool:
    """Прогрев в задачах сборки включён: воркер сборки либо координатор крупной выгрузки (``_large_sequential_warm``)."""
    return in_index_worker() or getattr(_warm_state, "large_sequential", False)


def _warm_open(path) -> None:
    """Открыть и закрыть ОБЫЧНЫЙ файл (в том числе по ссылке на обычный файл): FIFO, устройство, сокет и каталог не
    открываются — ``open()`` на FIFO без писателя не вернулся бы. ``None`` и ошибка — пропуск."""
    if path is None:
        return
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return
        fd = os.open(path, _WARM_OPEN_FLAGS)
    except (OSError, ValueError):
        return
    os.close(fd)


class _WarmAhead:
    """Прогрев упорядоченного списка на окно вперёд от позиции потребителя.

    ``items`` — элементы в порядке разбора; ``paths_of(item)`` — пути элемента к прогреву (без него — сам элемент; один
    путь или их набор, ``None`` пропускается), зовётся в потоке прогрева. Потребитель сообщает позицию: ``advance(i)`` (он у
    элемента ``i``) или перебором самого объекта (``for item in warm`` — элементы в исходном порядке). Прогрев берёт
    элементы по порядку списка, не дальше ``позиция + window``, пройденные потребителем пропускает. Контекстный
    менеджер: вход запускает ``threads`` потоков ``rlm-warm-N`` — только если прогрев включён (``_warm_enabled``) и
    элементов больше одного; выход (и исключение) останавливает прогрев, снимает невыполненное и дожидается потоков:
    после выхода ни один файл прогревом не открыт. Сбой прогрева потребителя не касается: не запустился поток — прогрев
    этого списка снят (задача идёт без него), прерывание при запуске — потоки остановлены и дождались до выхода, в том
    числе тот, чей ``start()`` прервали уже после запуска."""

    def __init__(
        self,
        items: Iterable,
        paths_of: Callable[[object], Iterable] | None = None,
        *,
        window: int | None = None,
        threads: int | None = None,
        seen: set[str] | None = None,
    ) -> None:
        self._items = items if isinstance(items, list) else list(items)
        self._paths_of = paths_of
        self._seen = seen
        self._window = max(1, _WARM_WINDOW if window is None else window)
        self._threads_wanted = max(1, _WARM_THREADS if threads is None else threads)
        self._cond = threading.Condition()
        self._position = -1
        self._woken = -1
        self._next = 0
        self._stopped = False
        self._threads: list[threading.Thread] = []

    def __enter__(self) -> _WarmAhead:
        if len(self._items) > 1 and _warm_enabled():
            # `__exit__` после сбоя `__enter__` не зовётся: сбой запуска потока разбирается здесь же. В список — только
            # запущенный поток (`join` незапущенного — `RuntimeError`).
            pending = None
            try:
                for n in range(min(self._threads_wanted, len(self._items))):
                    pending = threading.Thread(target=self._run, name=f"rlm-warm-{n}", daemon=True)
                    pending.start()
                    self._threads.append(pending)
                    pending = None
            except BaseException as exc:
                # Поток не запустился (ресурсы ОС: «can't start new thread») или запуск прервали: прогрев этого списка
                # снимается. Сначала признак остановки, затем — в ожидание и поток, чей `start()` не вернулся, но
                # который уже жив; не дошедший до своего кода поток увидит остановку раньше первого открытия файла.
                # Прогрев — только оптимизация: задача идёт без него; прерывание идёт дальше, когда потоки дождались.
                self._stop()
                if pending is not None and pending.is_alive():
                    self._threads.append(pending)
                self.close()
                if not isinstance(exc, Exception):
                    raise
                logger.debug("warm-ahead: thread start failed, continuing without warm", exc_info=True)
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __iter__(self) -> Iterator:
        for i, item in enumerate(self._items):
            self.advance(i)
            yield item

    def advance(self, position: int) -> None:
        """Потребитель дошёл до элемента ``position``: окно прогрева сдвигается."""
        if not self._threads or position <= self._position:
            return
        # Запись позиции без замка (атомарна; потоки читают её под замком условия). Ждущий поток будится, когда в окне
        # освободилась порция: на тёплом кеше прогрев всегда впереди, и будить его на каждый шаг — пробуждение и захват
        # GIL на каждый файл; проснувшийся берёт порцию подряд.
        self._position = position
        if position - self._woken >= _WARM_WAKE_BATCH or position + self._window >= len(self._items) - 1:
            with self._cond:
                self._woken = position
                self._cond.notify()

    def _claim(self) -> range | None:
        """Следующая порция элементов в окне (по порядку списка, не дальше ``позиция + window``): захват условия —
        раз на порцию, а не на каждый файл."""
        with self._cond:
            while True:
                if self._stopped:
                    return None
                if self._next < self._position:
                    self._next = self._position  # пройденное потребителем не греется
                if self._next >= len(self._items):
                    return None
                limit = min(self._position + self._window, len(self._items) - 1)
                if self._next <= limit:
                    start = self._next
                    self._next = min(limit + 1, start + _WARM_CLAIM)
                    return range(start, self._next)
                self._cond.wait()

    def _warm(self, path) -> None:
        if path is None:
            return
        seen = self._seen
        if seen is not None:
            key = os.fspath(path)
            if key in seen:
                return  # уже прогрет (и прочитан) этим сборщиком: повторное открытие ничего не даёт
            seen.add(key)
        _warm_open(path)

    def _run(self) -> None:
        items, paths_of, warm = self._items, self._paths_of, self._warm
        while True:
            claimed = self._claim()
            if claimed is None:
                return
            for index in claimed:
                if self._stopped:
                    return
                if index < self._position:
                    continue  # потребитель уже прошёл этот элемент
                try:
                    paths = items[index] if paths_of is None else paths_of(items[index])
                    if paths is None or isinstance(paths, (str, os.PathLike)):
                        warm(paths)
                        continue
                    for path in paths:
                        if self._stopped:
                            return
                        warm(path)
                except Exception:  # noqa: BLE001 — прогрев только оптимизация: его сбой разбора не касается
                    logger.debug("warm-ahead: item %d skipped", index, exc_info=True)

    def _stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def close(self) -> None:
        self._stop()
        for thread in self._threads:
            thread.join()
        self._threads = []


class _WarmSections:
    """Прогрев сборщика по разделам (``_metadata_tables``, ``_collect_templates``): ``section(items, paths_of)``
    останавливает прогрев прежнего раздела и греет на окно вперёд список нового (``_WarmAhead``) — перебор
    возвращённого объекта сдвигает окно; прогрев выключен (``_warm_enabled``) — отдаёт ``items`` как есть. Файл,
    прогретый одним разделом, другой не открывает заново (сборщик читает часть описателей дважды: у EDT раздел макетов
    — все ``.mdo`` владельцев, у обоих форматов раздел команд — описатели владельцев после цикла реквизитов). Выход из
    менеджера (и исключение) останавливает прогрев текущего раздела и дожидается его потоков."""

    def __init__(self) -> None:
        self._enabled = _warm_enabled()
        self._active: _WarmAhead | None = None
        self._seen: set[str] = set()

    def __enter__(self) -> _WarmSections:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def section(self, items: Iterable, paths_of: Callable[[object], object] | None = None) -> Iterable:
        self.close()
        if not self._enabled:
            return items
        warm = _WarmAhead(items, paths_of, seen=self._seen)
        self._active = warm.__enter__()
        return warm

    def close(self) -> None:
        active, self._active = self._active, None
        if active is not None:
            active.close()


def _no_warm_section(items: Iterable, paths_of: Callable[[object], object] | None = None) -> Iterable:
    """``_WarmSections.section`` без прогрева: прямой вызов ``_collect_templates`` вне сборщика метаданных."""
    return items


# ---------------------------------------------------------------------------
# v1.48.0: задачи сборки в общем пуле процессов (_index_workers)
# ---------------------------------------------------------------------------
def _rights_batches(base_path: str, workers: int) -> list[list[tuple[str, Path]]]:
    """Файлы прав порциями по объёму (крупный файл прав CF — десятки МБ): воркеру уходят пути, не содержимое.
    Последовательно — одна порция."""
    items = _rights_file_items(base_path)
    if workers <= 1 or len(items) <= 1:
        return [items] if items else []
    sizes: list[int] = []
    for _role_name, path in items:
        try:
            sizes.append(path.stat().st_size)
        except OSError:
            sizes.append(0)
    target = max(1, sum(sizes) // (workers * 3))
    batches: list[list[tuple[str, Path]]] = []
    current: list[tuple[str, Path]] = []
    acc = 0
    for item, size in zip(items, sizes):
        current.append(item)
        acc += size
        if acc >= target:
            batches.append(current)
            current, acc = [], 0
    if current:
        batches.append(current)
    return batches


def _submit_descriptor_jobs(
    pool: IndexTaskPool,
    base_path: str,
    *,
    build_metadata: bool,
    build_synonyms: bool,
    skip: frozenset[str] = frozenset(),
) -> dict[str, object]:
    """Коллекторы описателей полной сборки — независимые задачи общего пула: ставятся раньше батчей BSL, чтобы
    их очередь не оказалась за всем разбором. Каждый коллектор — прежняя функция с прежним результатом; права —
    порциями файлов (``_rights_batches``). ``skip`` — домены, чьи входы доказанно не менялись (полный скан со
    снимком): их коллекторы не ставятся."""
    jobs: dict[str, object] = {}
    if build_metadata and "metadata" not in skip:
        jobs["metadata"] = pool.submit(_collect_metadata_tables, base_path)
    if build_metadata and "forms" not in skip:
        jobs["forms"] = pool.submit(_collect_form_elements, base_path)
    # v1.50.0 (П7): запросы макетов СКД — свой коллектор (только с метаданными, как формы).
    if build_metadata and "template_queries" not in skip:
        jobs["template_queries"] = pool.submit(_collect_template_queries, base_path)
    if "rights" not in skip:
        jobs["roles"] = [
            pool.submit(_rights_batch_data, base_path, items) for items in _rights_batches(base_path, pool.workers)
        ]
    if build_synonyms and "synonyms" not in skip:
        jobs["synonyms"] = pool.submit(_collect_object_synonyms, base_path)
    jobs["file_paths"] = pool.submit(_collect_file_paths, base_path)
    jobs["config_meta"] = pool.submit(_parse_configuration_meta, base_path)
    return jobs


def _descriptor_results(pool: IndexTaskPool, jobs: dict[str, object]) -> dict[str, object]:
    """Результаты задач ``_submit_descriptor_jobs``; права склеиваются в порядке файлов."""
    out: dict[str, object] = {}
    for name, job in jobs.items():
        if name == "roles":
            out[name] = _merge_role_data(pool.result(future) for future in job)  # type: ignore[union-attr]
        else:
            out[name] = pool.result(job)  # type: ignore[arg-type]
    return out


class _ParseProgress:
    """Прогресс разбора BSL по фактически завершённым файлам: порции завершаются не по порядку, и крупный ранний
    модуль не скрывает работу остальных. Вызывается из потока пула — под замком."""

    def __init__(self, total: int, t0: float) -> None:
        self._total = total
        self._t0 = t0
        self._done = 0
        self._next = 1000
        self._lock = threading.Lock()

    def add(self, count: int) -> None:
        with self._lock:
            self._done += count
            while self._done >= self._next:
                elapsed = time.time() - self._t0
                logger.info(
                    "Progress: %d/%d files (%.0f files/sec)",
                    self._next,
                    self._total,
                    self._next / elapsed if elapsed > 0 else 0,
                )
                self._next += 1000


# ---------------------------------------------------------------------------
# v1.48.0: снимок входов доменов описателей (_index_snapshot) — пропуск неизменных доменов полным сканом
# ---------------------------------------------------------------------------
# Категории, чьи поддеревья `_collect_metadata_tables` читает целиком (`_glob_xml`: все .xml/.mdo) — там и содержимое
# `Template.xml` входит в описатели (тест сверяет список с вызовами `_glob_xml`).
_GLOB_XML_CATEGORIES = frozenset(
    {
        "EventSubscriptions",
        "ScheduledJobs",
        "FunctionalOptions",
        "Enums",
        "Subsystems",
        "HTTPServices",
        "WebServices",
        "XDTOPackages",
    }
)
# Файлы, которые коллекторы описателей открывают по содержимому (`.xdto` — пакеты EDT, `.command` — команды EDT).
_INPUT_HASH_SUFFIXES = (".xml", ".mdo", ".xdto", ".command", ".form", ".rights")
# v1.50.0 (П7): домен запросов макетов СКД (`template_queries`) — собственный коллектор и своя опись.
_SNAPSHOT_DOMAINS = ("descriptors", "forms", "rights", "synonyms", "overrides", "template_queries")


def _descriptor_hash_rule(rel: str) -> bool:
    """Хешировать ли файл описи основной: всё, что коллекторы могут прочитать по содержимому. Содержимое макета —
    `Template.xml` в каталоге `Ext` (`…/Templates/<Имя>/Ext/`, `CommonTemplates/<Имя>/Ext/`) — только в поддеревьях
    `_GLOB_XML_CATEGORIES`; прочие решает `_payloads_read_as_descriptor`. Имя `Template.xml` вне `Ext` — описатель
    (макет, общий макет, объект, команда с именем `Template`): хешируется."""
    low = rel.lower()
    if not low.endswith(_INPUT_HASH_SUFFIXES):
        return False
    if low.endswith("/ext/template.xml"):
        return rel.split("/", 1)[0] in _GLOB_XML_CATEGORIES
    return True


def _payloads_read_as_descriptor(inv) -> list[str]:
    """`<Категория>/<Объект>/Ext/Template.xml` объекта без `<Объект>.xml` рядом и без `<Объект>/<Объект>.mdo`:
    последний шаг `_find_metadata_xml` (и выбор описателя синонимов) берёт первый `.xml` из `Ext` — им может оказаться
    содержимое общего макета. Такой файл хешируется; содержимое макетов объектов (`…/Templates/…`) коллекторы не
    читают."""
    files = set(inv.files)
    out: list[str] = []
    for rel in inv.files:
        parts = rel.split("/")
        if rel in inv.hashes or len(parts) != 4 or parts[3].lower() != "template.xml" or parts[2].lower() != "ext":
            continue
        cat, obj = parts[0], parts[1]
        if f"{cat}/{obj}.xml" not in files and f"{cat}/{obj}/{obj}.mdo" not in files:
            out.append(rel)
    return out


def _overrides_inputs_digest(
    base_path: str, descriptors: str | None, detection: _ExtensionDetection | None = None
) -> str | None:
    """Входы перехватов основной конфигурации: результат детекта соседей, деревья расширений (пути, каталоги, хеши
    BSL и описателей) и дайджест описателей основной (формы основной — цель перехвата из формы). Модули и методы
    основной — из БД: пропуск перехватов допустим только без BSL-дельты (решает вызывающий). Индекс на самом
    расширении — ``None``: перехваты перечитываются всегда. ``detection`` — детект операции, общий с перехватами."""
    from rlm_tools_bsl._index_snapshot import UNREADABLE, digest, inventory_tree
    from rlm_tools_bsl.extension_detector import ConfigRole

    if descriptors is None:
        return None
    try:
        ctx = (detection or _ExtensionDetection(base_path)).get()
    except Exception:
        return None
    current = ctx.current
    if current.role == ConfigRole.EXTENSION:
        return None
    parts: list = [["role", str(getattr(current.role, "value", current.role))], ["main", descriptors]]
    if current.role == ConfigRole.MAIN:
        for ext in ctx.nearby_extensions:
            inv = inventory_tree(ext.path, hash_rule=lambda rel: rel.lower().endswith((*_INPUT_HASH_SUFFIXES, ".bsl")))
            if not inv.usable or UNREADABLE in inv.hashes.values():
                return None
            parts.append(["ext", str(ext.path), ext.name, ext.purpose, inv.dirs, inv.files, sorted(inv.hashes.items())])
    return digest(parts)


def _input_digests(
    base_path: str,
    *,
    build_metadata: bool,
    build_synonyms: bool,
    stop: threading.Event | None = None,
    detection: _ExtensionDetection | None = None,
) -> dict[str, str | None]:
    """Дайджесты входов доменов описателей по СОДЕРЖИМОМУ (хеш) для снимка ``_index_snapshot``: ``descriptors`` —
    надмножество входов ``_collect_metadata_tables`` (все каталоги, пути всех файлов, кроме BSL, хеши описателей);
    ``forms``/``rights``/``synonyms`` — прежнее обнаружение своего коллектора с хешами найденных файлов (у прав — и
    порядок: от него зависит дедуп ссылок); ``overrides`` — ``_overrides_inputs_digest`` (``detection`` — детект
    операции, общий с перехватами). ``None`` у домена — доказать неизменность нельзя (ссылка на каталог, непрочитанный
    каталог или файл)."""
    from rlm_tools_bsl._index_snapshot import UNREADABLE, digest, file_hash, inventory_tree

    base = Path(base_path)
    inv = inventory_tree(
        base, hash_rule=_descriptor_hash_rule, skip_file=lambda rel: rel.lower().endswith(".bsl"), stop=stop
    )
    for rel in _payloads_read_as_descriptor(inv):
        inv.hashes[rel] = file_hash(base / rel)
    out: dict[str, str | None] = dict.fromkeys(_SNAPSHOT_DOMAINS)
    if not inv.usable or UNREADABLE in inv.hashes.values():
        return out

    def _hash(path: Path) -> tuple[str, str]:
        rel = path.relative_to(base).as_posix()
        value = inv.hashes.get(rel)
        return rel, value if value is not None else file_hash(path)

    def _domain(entries: list) -> str | None:
        return None if any(entry[-1] == UNREADABLE for entry in entries) else digest(entries)

    out["descriptors"] = digest([inv.dirs, [[rel, inv.hashes.get(rel, "")] for rel in inv.files]])
    if build_metadata:
        out["forms"] = _domain(sorted([cat, obj, form, *_hash(path)] for cat, obj, form, path in _form_files(base)))
        # v1.50.0 (П7): опись макетов СКД — файлы содержимого и описатели CF (тип макета решает обнаружение).
        templates = []
        for cat, obj, name, path in _template_query_files(base):
            descriptor = path.parent.parent.with_suffix(".xml") if path.name == "Template.xml" else None
            templates.append([cat, obj, name, *_hash(path), *(_hash(descriptor) if descriptor else ("", ""))])
        out["template_queries"] = _domain(sorted(templates))
    layout = "root" if (base / "Roles").is_dir() else "nested"
    rights = [[role, *_hash(path)] for role, path in _rights_file_items(base_path)]
    out["rights"] = _domain([["layout", layout], *rights]) if all(r[-1] != UNREADABLE for r in rights) else None
    if build_synonyms:
        out["synonyms"] = _domain(
            sorted([cat, obj, *_hash(base / rel)] for cat, obj, rel in _iter_metadata_xml_files(base_path))
        )
    out["overrides"] = _overrides_inputs_digest(base_path, out["descriptors"], detection)
    return out


class _InputFingerprint:
    """Расчёт ``_input_digests`` для снимка. ``background`` (крупная выгрузка) — в фоне на время сборки: опись с хешами
    идёт рядом с разбором BSL. Иначе — в вызывающем потоке в ``result()`` (в конце сборки): у малой выгрузки фоновый
    поток только спорит с коллекторами за GIL. Сбой — без снимка (следующий полный скан идёт прежним путём), сборку он
    не касается."""

    def __init__(
        self,
        base_path: str,
        *,
        build_metadata: bool,
        build_synonyms: bool,
        background: bool = True,
        detection: _ExtensionDetection | None = None,
    ) -> None:
        self._args = (base_path, build_metadata, build_synonyms)
        self._detection = detection
        self._digests: dict[str, str | None] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if background:
            self._thread = threading.Thread(target=self._run, name="rlm-index-inputs-walk", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        base_path, build_metadata, build_synonyms = self._args
        try:
            self._digests = _input_digests(
                base_path,
                build_metadata=build_metadata,
                build_synonyms=build_synonyms,
                stop=self._stop,
                detection=self._detection,
            )
        except Exception:
            logger.warning("index input fingerprint failed; no snapshot this time", exc_info=True)

    def result(self) -> dict[str, str | None] | None:
        if self._thread is None:
            self._run()
        else:
            self._thread.join()
        return None if self._stop.is_set() else self._digests

    def close(self) -> None:
        """Остановить расчёт (сборка завершилась или упала) и дождаться потока: после возврата ни один файл описью
        не открыт."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join()


def _skipped_domains(
    snapshot: dict | None, digests: dict[str, str | None], conn: sqlite3.Connection, bsl_changed: bool
) -> frozenset[str]:
    """Домены полного скана, которые не перечитываются: дайджест входов совпал со снимком, привязанным к этому
    индексу (``_snapshot_binds``). Перехваты — только без BSL-дельты: их привязка читает modules/methods основной.
    Права при перечитываемых метаданных — только если у каждой роли один файл прав: тогда ссылки ролей выводятся из
    итоговой role_rights без зависимости от порядка файлов."""
    if snapshot is None:
        return frozenset()
    stored = snapshot.get("domains") or {}

    def same(name: str) -> bool:
        return digests.get(name) is not None and stored.get(name) == digests[name]

    skip = {
        domain
        for domain, key in (
            ("metadata", "descriptors"),
            ("forms", "forms"),
            ("rights", "rights"),
            ("template_queries", "template_queries"),
        )
        if same(key)
    }
    if same("synonyms"):
        skip.add("synonyms")
    if same("overrides") and not bsl_changed:
        skip.add("overrides")
    if "rights" in skip and "metadata" not in skip and not _one_rights_file_per_role(conn):
        skip.discard("rights")
    return frozenset(skip)


def _one_rights_file_per_role(conn: sqlite3.Connection) -> bool:
    try:
        return (
            conn.execute("SELECT 1 FROM role_flags GROUP BY role_name HAVING COUNT(*) > 1 LIMIT 1").fetchone() is None
        )
    except sqlite3.OperationalError:
        return False


def _form_ref_rows(conn: sqlite3.Connection) -> list[tuple]:
    """Строки видов форм в metadata_references — сохранить на время перезаписи ссылок описателей."""
    try:
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT source_object, source_category, ref_object, ref_kind, used_in, path, line "
                f"FROM metadata_references WHERE ref_kind IN {_FORM_SOURCE_REF_KINDS_SQL}"  # noqa: S608
            )
        ]
    except sqlite3.OperationalError:
        return []


def _insert_ref_rows(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    conn.executemany(
        "INSERT INTO metadata_references (source_object, source_category, ref_object, ref_kind, used_in, path, line) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )


def _rebuild_role_rights_refs(conn: sqlite3.Connection) -> None:
    """Ссылки ролей (категория ``Roles``) заново из итоговой role_rights — тот же итог, что у шага прав."""
    try:
        conn.execute("DELETE FROM metadata_references WHERE source_category = 'Roles'")
    except sqlite3.OperationalError:
        return
    rows = [tuple(r) for r in conn.execute("SELECT role_name, object_name, right_name, file FROM role_rights")]
    if rows:
        _insert_role_rights_refs(conn, rows)


def _snapshot_options(conn: sqlite3.Connection) -> dict[str, str | None]:
    return {key: IndexBuilder._meta_get(conn, key) for key in ("has_calls", "has_metadata", "has_fts", "has_synonyms")}


def _publish_snapshot(conn: sqlite3.Connection, db_path: Path, digests: dict[str, str | None] | None) -> None:
    """Опубликовать снимок после успешной операции (сборка, полный скан): привязка — к только что записанным
    ``built_at``, поколению, опциям, корню и коду."""
    from rlm_tools_bsl._index_snapshot import code_fingerprint, write_snapshot

    if digests is None:
        return
    write_snapshot(
        db_path,
        {
            "builder_version": BUILDER_VERSION,
            "code": code_fingerprint(),
            "base_path": IndexBuilder._meta_get(conn, "base_path"),
            "built_at": IndexBuilder._meta_get(conn, "built_at"),
            "options": _snapshot_options(conn),
            "domains": digests,
        },
    )


def _snapshot_binds(snapshot: dict | None, conn: sqlite3.Connection) -> bool:
    """Снимок описывает именно этот индекс: поколение, код, корень, опции и точный ``built_at``."""
    from rlm_tools_bsl._index_snapshot import code_fingerprint

    if snapshot is None:
        return False
    return (
        snapshot.get("builder_version") == BUILDER_VERSION
        and IndexBuilder._meta_get(conn, "builder_version") == str(BUILDER_VERSION)
        and snapshot.get("code") == code_fingerprint()
        and snapshot.get("base_path") == IndexBuilder._meta_get(conn, "base_path")
        and snapshot.get("built_at") == IndexBuilder._meta_get(conn, "built_at")
        and snapshot.get("options") == _snapshot_options(conn)
    )


# v1.51.0: пересборка на месте очищает схему DROP каждого объекта — SQLite обходит страницы B-деревьев (внутренние,
# листовые, переполнения) в своём порядке, и на холодном файле индекса это случайное чтение диска (замер: индекс 2,4 ГБ
# — ~45 с против ~4 с после чтения файла подряд). Поэтому перед очисткой старый файл читается подряд.
_DB_PREREAD_MIN_BYTES = 64 * 1024 * 1024
_DB_PREREAD_CHUNK = 1 << 20


def _preread_db_file(db_path: Path) -> None:
    """Прочитать файл прежнего индекса подряд перед очисткой схемы на месте: отдельным дескриптором, только чтение
    (соединение сборки открыто — файл делится на чтение и запись), в один буфер. Файл меньше
    ``_DB_PREREAD_MIN_BYTES`` (свежая сборка, малый индекс) или ошибка — пропуск: это только оптимизация."""
    try:
        if db_path.stat().st_size < _DB_PREREAD_MIN_BYTES:
            return
        buffer = bytearray(_DB_PREREAD_CHUNK)
        with open(db_path, "rb", buffering=0) as fh:
            while fh.readinto(buffer):
                pass
    except OSError:
        logger.debug("old index pre-read skipped: %s", db_path, exc_info=True)


def _remove_stale_spools(index_dir: Path) -> None:
    """Удалить spool прерванной операции (процесс убит до ``close``): операция держит блокировку индекса, поэтому
    любой spool в его каталоге — чужой и мёртвый."""
    try:
        stale = list(index_dir.glob(".bsl_index.spool-*.tmp"))
    except OSError:
        return
    for path in stale:
        try:
            path.unlink()
        except OSError:
            logger.debug("stale index spool %s not removed", path, exc_info=True)


# ---------------------------------------------------------------------------
# IndexBuilder
# ---------------------------------------------------------------------------
class IndexBuilder:
    """Builds and incrementally updates the SQLite method index."""

    @staticmethod
    def _save_dirty_snapshot(
        conn: sqlite3.Connection,
        base_path: str,
        prefix: str,
        *,
        preserve_on_unreliable: bool,
        current: _GitDirtyResult | None = None,
    ) -> str | None:
        """Persist the git dirty snapshot together with its reliability flag.

        On a **reliable** detection: stores ``git_dirty_paths`` and clears
        ``git_dirty_unreliable`` (=0) so the next update may use the git fast path.

        On an **unreliable** detection (best-effort command timed out / failed):
        sets ``git_dirty_unreliable`` (=1) so the next update is forced into a
        correct full scan. When *preserve_on_unreliable* (update callsites, a
        previous good snapshot exists) the stale-but-good ``git_dirty_paths`` is
        kept intact rather than overwritten with a partial set; otherwise (fresh
        build, no prior snapshot) the partial set is stored as best-effort info.

        Returns the unreliable reason (or ``None`` when reliable).

        ``current`` (v1.48.0) — уже снятый надёжный набор тех же команд (начало git-быстрого пути): исходники в
        пределах операции не меняются, второй запуск git дал бы тот же набор.
        """
        result = current if current is not None else _git_current_dirty(base_path, prefix)
        if result.unreliable_reason is not None:
            conn.execute("INSERT OR REPLACE INTO index_meta (key, value) VALUES ('git_dirty_unreliable', '1')")
            if not preserve_on_unreliable:
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    ("git_dirty_paths", json.dumps(sorted(result.paths), ensure_ascii=False)),
                )
            logger.info("dirty snapshot unreliable (%s) — git_dirty_unreliable=1", result.unreliable_reason)
            return result.unreliable_reason
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("git_dirty_paths", json.dumps(sorted(result.paths), ensure_ascii=False)),
        )
        conn.execute("INSERT OR REPLACE INTO index_meta (key, value) VALUES ('git_dirty_unreliable', '0')")
        return None

    # --- In-place rebuild support (v1.26.0, Finding #1) -------------------------
    # Keys preserved across the in-place schema clear: the marker itself + the
    # intended build options (recovery via _update_locked reads these — clearing
    # them would silently downgrade calls/metadata/fts/synonyms on a recovery build).
    _MARKER_PRESERVE_KEYS = (
        "build_in_progress",
        "has_calls",
        "has_metadata",
        "has_fts",
        "has_synonyms",
    )

    def _self_heal_db(self, db_path: Path) -> None:
        """Before an in-place rebuild, ensure db_path is absent OR a valid SQLite with a
        key/value ``index_meta`` (``key`` as PRIMARY KEY). A corrupt/incompatible file is
        unlinked & recreated — safe, because a healthy open ``IndexReader`` cannot exist
        on a corrupt file (no live handle to clash with). Cheap probe (``SELECT 1 FROM
        index_meta LIMIT 1`` + ``PRAGMA table_info`` pk check), NOT a full
        ``PRAGMA integrity_check`` (that would full-scan the whole DB on EVERY build)."""
        if not db_path.exists():
            return
        valid = False
        try:
            probe = sqlite3.connect(_readonly_uri(db_path), uri=True)
            try:
                probe.execute("SELECT 1 FROM index_meta LIMIT 1").fetchone()
                # table_info columns: (cid, name, type, notnull, dflt_value, pk).
                # `key` must be the PRIMARY KEY (pk > 0) — else INSERT OR REPLACE on the
                # marker could spawn duplicate rows with no row-order guarantee.
                cols = probe.execute("PRAGMA table_info(index_meta)").fetchall()
                valid = any(c[1] == "key" and c[5] > 0 for c in cols)
            finally:
                probe.close()
        except sqlite3.Error:
            valid = False
        if valid:
            return
        logger.warning("build: existing index at %s is invalid/incompatible — recreating", db_path)
        try:
            db_path.unlink()
        except OSError as exc:
            # Windows: a live handle (very unlikely on a corrupt file) blocks unlink.
            raise RuntimeError(
                f"Cannot self-heal corrupt index at {db_path}: {exc}. Close active sessions and retry."
            ) from exc

    def _drop_all_objects_except_meta(self, conn: sqlite3.Connection) -> None:
        """DROP every table/view/trigger/index except ``index_meta`` (FTS5-safe).

        Order: triggers → views → ordinary tables → fts5-virtual → leftover indexes.
        ``index_meta`` is preserved (it holds the build_in_progress marker). FTS5 virtual
        tables are detected by ``sql LIKE '%USING fts5%'`` and dropped BY NAME; their
        shadow tables (``<fts>_config/_data/_idx/_docsize/_content``) are excluded from
        the explicit list (they cascade from the virtual-table drop) — addressed by the
        found fts name, NOT a global suffix (codex round 12). ``IF EXISTS`` everywhere
        (anti-regression on sqlite_master ordering)."""
        rows = conn.execute(
            "SELECT name, type, sql FROM sqlite_master "
            "WHERE type IN ('table','view','trigger','index') "
            "AND name NOT LIKE 'sqlite_%' AND name != 'index_meta'"
        ).fetchall()
        fts_names = {name for (name, _type, sql) in rows if sql and "using fts5" in sql.lower()}
        shadows = {f"{fts}_{suf}" for fts in fts_names for suf in ("config", "data", "idx", "docsize", "content")}

        for name, type_, _sql in rows:
            if type_ == "trigger":
                conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
        for name, type_, _sql in rows:
            if type_ == "view":
                conn.execute(f'DROP VIEW IF EXISTS "{name}"')
        for name, type_, _sql in rows:
            if type_ == "table" and name not in fts_names and name not in shadows:
                conn.execute(f'DROP TABLE IF EXISTS "{name}"')
        for fts in fts_names:
            conn.execute(f'DROP TABLE IF EXISTS "{fts}"')  # cascades its shadow tables
        for name, type_, _sql in rows:
            if type_ == "index":
                conn.execute(f'DROP INDEX IF EXISTS "{name}"')

    def _begin_inplace_rebuild(
        self, conn: sqlite3.Connection, opts: dict[str, bool], *, defer_calls_indexes: bool = False
    ) -> None:
        """In-place rebuild prologue (no unlink/rename → safe under an open RO reader on
        Windows). Order matters — covers the whole dangerous window:
          (a) ensure ``index_meta`` exists; (b) ``build_in_progress=1`` + intended build
              options (``has_*``) + **commit** (durable marker BEFORE any destructive op;
              recovery reads the right options); (c) DROP every object except
              ``index_meta`` (FTS5-safe); (d) ``executescript(_SCHEMA_SQL)`` recreates
              empty tables; (e) DELETE stale meta keys (built_at/bsl_count/paths_hash/
              version/config_*) PRESERVING the marker + build options → strict-check can't
              mistake a mid-fail for FRESH.

        ``defer_calls_indexes`` — схема без индексов ``calls`` (``_CALLS_INDEX_SQL``): их создает
        вызывающий после массовой вставки, под тем же маркером ``build_in_progress``."""
        conn.execute("CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT OR REPLACE INTO index_meta (key, value) VALUES ('build_in_progress', '1')")
        for key, flag in (
            ("has_calls", opts["has_calls"]),
            ("has_metadata", opts["has_metadata"]),
            ("has_fts", opts["has_fts"]),
            ("has_synonyms", opts["has_synonyms"]),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                (key, "1" if flag else "0"),
            )
        conn.commit()
        self._drop_all_objects_except_meta(conn)
        conn.executescript(_SCHEMA_NO_CALLS_INDEX_SQL if defer_calls_indexes else _SCHEMA_SQL)
        placeholders = ",".join("?" * len(self._MARKER_PRESERVE_KEYS))
        conn.execute(
            f"DELETE FROM index_meta WHERE key NOT IN ({placeholders})",  # noqa: S608 — fixed-tuple
            self._MARKER_PRESERVE_KEYS,
        )
        conn.commit()

    def _finish_inplace_rebuild(self, conn: sqlite3.Connection) -> None:
        """Success gate: clear the build_in_progress marker (data is now complete).
        Marker cleared ⇔ index usable (this is the ONLY place it is cleared)."""
        conn.execute("DELETE FROM index_meta WHERE key = 'build_in_progress'")
        conn.commit()

    def _finalize_build_best_effort(self, conn: sqlite3.Connection) -> None:
        """Commit any pending writes, then ANALYZE + VACUUM (best-effort), then clear the
        marker. The leading commit makes finalize SELF-CONTAINED — VACUUM cannot run inside
        an open transaction. (Verified empirically: callers already commit before this and
        ANALYZE runs in autocommit — ``conn.in_transaction`` is False after it — so VACUUM
        already succeeds today; the commit is defensive against a future caller leaving a
        transaction open, NOT a fix for a current failure.) ANALYZE/VACUUM affect only
        size/planner, never data validity; ``except sqlite3.Error`` only (must not mask
        KeyboardInterrupt/MemoryError). Marker cleared AFTER VACUUM = single success gate.

        VACUUM — только когда свободных страниц не меньше ``_VACUUM_MIN_FREE_RATIO`` файла: он
        переписывает весь файл (ERP — 2 ГБ), а после пересборки на месте страницы прежнего
        содержимого заняты новым (замер ДО3: 0 свободных из 70 тыс. и в свежей сборке, и поверх
        старой). Сборка с меньшим составом (меньше модулей, без графа) освобождает место — тогда
        VACUUM идет, как прежде."""
        try:
            conn.commit()
        except sqlite3.Error as exc:
            logger.warning("finalize: pre-VACUUM commit failed (best-effort): %s", exc)
        for stmt in ("ANALYZE", "VACUUM"):
            if stmt == "VACUUM" and not self._vacuum_worthwhile(conn):
                continue
            try:
                conn.execute(stmt)
            except sqlite3.Error as exc:
                logger.warning("%s failed (best-effort): %s", stmt, exc)
        self._finish_inplace_rebuild(conn)

    @staticmethod
    def _vacuum_worthwhile(conn: sqlite3.Connection) -> bool:
        """VACUUM освободит заметное место: доля свободных страниц не меньше порога; не удалось
        узнать — да (прежнее поведение)."""
        try:
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        except sqlite3.Error:
            return True
        return pages > 0 and free >= pages * _VACUUM_MIN_FREE_RATIO

    def build(
        self,
        base_path: str,
        build_calls: bool = True,
        build_metadata: bool = True,
        build_fts: bool = True,
        build_synonyms: bool = True,
    ) -> Path:
        """Full build of the method index.

        Scans all .bsl files under base_path, extracts methods and optionally
        a heuristic call graph, and writes results to a SQLite database.

        Args:
            base_path: Root directory of the 1C configuration.
            build_calls: Whether to build the call graph.
            build_metadata: Whether to parse Level-2 metadata (ES/SJ/FO).
            build_fts: Whether to build FTS5 full-text search index.
            build_synonyms: Whether to build object synonyms table.

        Returns:
            Path to the created database file.
        """
        db_path = get_index_db_path(base_path)
        # v1.35.2 (#34-B): раньше отсюда уходил голый PermissionError с путём
        # внутри ~/.cache, и человек не мог понять, ни почему корень оказался
        # там, ни какой переменной его двигать. Второй mkdir в _build_locked
        # бьёт по тому же родителю уже после успешного первого — своей обёртки
        # не требует.
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            root, root_rule = describe_index_root()
            raise RuntimeError(
                f"Не удалось создать каталог индекса {db_path.parent}: {exc}. "
                f"Корень индексов — {root} ({root_rule}). "
                "Задайте RLM_INDEX_DIR на каталог с правом записи и повторите."
            ) from exc

        lock = _BuildLock(db_path)
        # v1.35.2 (#34-B, ВТОРОЙ маршрут к той же голой трассировке): mkdir выше
        # ничего не доказывает про право записи — на СУЩЕСТВУЮЩЕМ каталоге
        # mkdir(exist_ok=True) проходит и при запрете записи, и тогда первый
        # отказ прилетает уже на lock-файле. os.open(O_CREAT|O_RDWR) в acquire()
        # стоит ВЫШЕ её собственного except, поэтому OSError уходил наверх как
        # есть, и человек снова получал трассировку с путём внутри ~/.cache
        # вместо указания на переменную. RuntimeError "сборка уже идёт" из
        # acquire() сюда не попадает: он не OSError и проходит насквозь.
        try:
            lock.acquire()
        except OSError as exc:
            root, root_rule = describe_index_root()
            raise RuntimeError(
                f"Не удалось создать файл блокировки индекса {lock.lock_path}: {exc}. "
                f"Каталог индекса существует, но недоступен для записи. "
                f"Корень индексов — {root} ({root_rule}). "
                "Задайте RLM_INDEX_DIR на каталог с правом записи и повторите."
            ) from exc
        try:
            return self._build_locked(base_path, db_path, build_calls, build_metadata, build_fts, build_synonyms)
        finally:
            lock.release()

    def _build_locked(
        self,
        base_path: str,
        db_path: Path,
        build_calls: bool,
        build_metadata: bool,
        build_fts: bool,
        build_synonyms: bool,
    ) -> Path:
        """Internal build with lock already acquired.

        In-place rebuild (v1.26.0): the DB file is NOT unlink/rename'd on the normal
        path — on Windows that PermissionErrors under an open RO ``IndexReader``. The
        schema is cleared IN PLACE under a ``build_in_progress`` marker (concurrent old
        readers degrade via ``_transient_safe``; new sessions are refused until done).
        Self-heal unlinks ONLY a corrupt/incompatible file (no healthy reader can hold
        it). M1: the connection lifecycle is wrapped in try/finally so a mid-build
        exception never leaks the handle / WAL."""
        # Self-heal: recreate only a corrupt/incompatible file. Normal path NEVER
        # unlinks → no Windows reader clash (the actual root of H1).
        self._self_heal_db(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        try:
            # v1.48.0: дайджесты входов для снимка (_InputFingerprint) у крупной выгрузки — в фоне, у малой — в конце
            # сборки (фоновые потоки лишь спорят с коллекторами за GIL); закрываются здесь же — и при ошибке сборки.
            # v1.51.0: фонового прогрева описателей координатора нет — задачи сборки греют свои файлы сами
            # (_WarmAhead), а прочитанное координатором задолго до сборщиков к ним не доживало.
            large = _large_export(base_path)
            # Детект соседних конфигураций — один на сборку: перехваты и дайджест перехватов для снимка.
            detection = _ExtensionDetection(base_path)
            fingerprint = _InputFingerprint(
                base_path,
                build_metadata=build_metadata,
                build_synonyms=build_synonyms,
                background=large,
                detection=detection,
            )
            try:
                # v1.51.0: задачи пула, исполняемые в этом потоке (последовательный режим крупной выгрузки), греют свои
                # файлы, как в воркере (_large_sequential_warm).
                with _large_sequential_warm() if large else contextlib.nullcontext():
                    return self._build_into_conn(
                        conn,
                        base_path,
                        db_path,
                        build_calls,
                        build_metadata,
                        build_fts,
                        build_synonyms,
                        fingerprint,
                        detection,
                        large=large,
                    )
            finally:
                fingerprint.close()
        finally:
            conn.close()

    def _build_into_conn(
        self,
        conn: sqlite3.Connection,
        base_path: str,
        db_path: Path,
        build_calls: bool,
        build_metadata: bool,
        build_fts: bool,
        build_synonyms: bool,
        fingerprint: _InputFingerprint | None = None,
        detection: _ExtensionDetection | None = None,
        *,
        large: bool,
    ) -> Path:
        """Build into an already-open connection (the caller opened it and closes it in
        a finally — M1). In-place: set the marker + clear the schema before populating,
        and clear the marker only after ANALYZE/VACUUM (success gate).

        ``large`` (v1.51.0) — крупная выгрузка (``_large_export`` вызывающего): пул процессов заводится в начале, обход
        BSL — его первой задачей (``_discover_bsl``), задачи описаний — сразу за ним. Малая — прежний порядок: обход в
        координаторе, затем пустая сборка либо последовательный пул."""
        opts = {
            "has_calls": build_calls,
            "has_metadata": build_metadata,
            "has_fts": build_fts,
            "has_synonyms": build_synonyms,
        }
        # v1.48.0: снимок входов прежней сборки — удалить до первой записи (не удалось — ошибка до изменений БД).
        remove_snapshot(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Кеш страниц на время сборки (соединение закрывает вызывающий): со штатными ~2 МБ вставка
        # миллионов строк вызовов упирается в промахи по B-деревьям (ДО3: 9,9 с → 3,4 с).
        conn.execute(f"PRAGMA cache_size=-{_BUILD_CACHE_KIB}")

        logger.info("Building method index for %s -> %s", base_path, db_path)
        t0 = time.time()

        base = Path(base_path)

        def found(files: list[Path]) -> tuple[int, str]:
            """Обнаруженные BSL: журнал «Found N» и хеш путей (тот же у обоих порядков сборки)."""
            logger.info("Found %d .bsl files", len(files))
            return len(files), _paths_hash([Path(f).relative_to(base).as_posix() for f in files])

        # Discover all .bsl files. v1.51.0: у крупной выгрузки обход — первая задача пула (ниже), здесь его нет.
        bsl_files: list[Path] = []
        total_files, paths_hash = 0, ""
        if not large:
            bsl_files = sorted(base.rglob("*.bsl"))
            total_files, paths_hash = found(bsl_files)

        if total_files == 0 and not large:
            # Empty rebuild — same in-place marker lifecycle; populate empty tables +
            # file_paths + meta only (codex round 8: must NOT skip the cleanup, else stale
            # modules/methods/calls would survive the now-unlink-free rebuild).
            _preread_db_file(db_path)  # v1.51.0: очистка схемы — по прочитанному подряд файлу, не случайным чтением
            self._begin_inplace_rebuild(conn, opts)
            fp_rows = _collect_file_paths(base_path)
            _insert_file_paths(conn, fp_rows)
            self._write_meta(
                conn,
                base_path,
                0,
                _paths_hash([]),  # round 21: NOT "" — else check_index_strict false STALE on a valid empty index
                build_calls,
                build_metadata,
                build_fts=build_fts,
                file_paths_count=len(fp_rows),
                build_synonyms=build_synonyms,
            )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("has_extension_overrides", "0"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("extension_overrides_count", "0"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("has_form_elements", "0"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("form_elements_count", "0"),
            )
            # Save git HEAD so first update can use git fast path
            if _git_available(base_path):
                head = _git_head_sha(base_path)
                if head:
                    conn.execute(
                        "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                        ("git_head_commit", head),
                    )
                    repo_info = _git_repo_info(base_path)
                    if repo_info:
                        _, pfx = repo_info
                        # Fresh build: no prior snapshot to preserve. On unreliable
                        # detection the flag forces a full scan on the first update.
                        self._save_dirty_snapshot(conn, base_path, pfx, preserve_on_unreliable=False)
            conn.commit()
            self._finalize_build_best_effort(conn)
            return db_path

        # v1.48.0: разбор BSL — порциями в процессах, вместе с коллекторами описателей в одном бюджете CPU;
        # результаты разбора — во временный spool рядом с индексом, а не в память. Схема очищается только после
        # разбора: сбой разбора или коллектора оставляет прежний индекс целым. v1.51.0: процессы — по `large` (то же
        # условие, что «.bsl больше `_PARALLEL_MIN_BSL_FILES`»: счёт вызывающего тем же `rglob`).
        workers, workers_source = resolve_index_workers()
        if not large:
            workers = 1
        _remove_stale_spools(db_path.parent)
        spool = ResultSpool(db_path.parent)
        try:
            with IndexTaskPool(workers, label="build") as pool:
                # v1.51.0: у крупной выгрузки обход BSL — ПЕРВАЯ задача пула: в процессе-воркере он не делит GIL с
                # потоками координатора, а задачи описаний (им список BSL не нужен) встают сразу за ним. Сбой обхода —
                # ошибка операции здесь, до любых изменений БД.
                discovery = pool.submit(_discover_bsl, base_path) if large else None
                jobs = _submit_descriptor_jobs(
                    pool, base_path, build_metadata=build_metadata, build_synonyms=build_synonyms
                )
                if discovery is not None:
                    bsl_files = pool.result(discovery)
                    total_files, paths_hash = found(bsl_files)
                progress = _ParseProgress(total_files, t0)
                for blob in pool.map_ordered(
                    _parse_bsl_batch,
                    ((batch, base_path, build_calls) for batch in bsl_batches(bsl_files, pool.workers)),
                    window=4 * pool.workers,
                    on_done=progress.add,
                    weights=lambda item: len(item[0]),
                ):
                    spool.append(blob)
                descriptors = _descriptor_results(pool, jobs)
                parallel = pool.parallel
                granted = pool.workers
            logger.info(
                "Parsed %d .bsl files in %.1fs (%s; workers %s; spool %.1f MB)",
                total_files,
                time.time() - t0,
                "processes" if parallel else "sequential",
                f"{granted} ({workers_source})" if parallel else 1,
                spool.bytes / 1e6,
            )

            # Write to SQLite — in-place: set the build_in_progress marker + clear the schema
            # before populating (conn is opened AND closed by the caller — M1 try/finally).
            # v1.51.0: прежний файл индекса — сначала чтением подряд (`_preread_db_file`), затем очистка схемы.
            _preread_db_file(db_path)
            self._begin_inplace_rebuild(conn, opts, defer_calls_indexes=True)

            bsl_stats = self._bulk_insert_batches(conn, spool, build_calls)
        finally:
            spool.close()
        conn.executescript(_CALLS_INDEX_SQL)
        self._refresh_call_resolution_stats(conn)

        # Level-1 metadata: Configuration XML
        config_meta = descriptors["config_meta"]

        # Level-2 metadata: ES, SJ, FO
        if build_metadata:
            md_tables = descriptors["metadata"]
            _insert_metadata_tables(conn, md_tables)

        # Level-3: register movements (in-band, already extracted)
        # Строки source='manager_code' проходят через каталог регистров: извлечение
        # из ManagerModule статически неоднозначно, и без сверки в таблицу попали бы
        # имена полей набора записей.
        known_registers = _known_register_names(base)
        all_movements, dropped_manager = _movement_rows_for_insert(bsl_stats.movement_results, known_registers)
        if all_movements:
            conn.executemany(_MOVEMENTS_INSERT_SQL, all_movements)
            conn.commit()
            logger.info(
                "Register movements: %d entries (manager_code rows dropped by register catalog: %d)",
                len(all_movements),
                dropped_manager,
            )

        # Level-3: role rights (parallel regex parsing)
        # v16: флаг setForNewObjects и исключения берутся ТЕМ ЖЕ проходом —
        # второе чтение 242 МБ файлов прав ради флага недопустимо.
        _role_data = descriptors["roles"]
        role_rights = _role_data.rights
        _insert_role_flags(conn, _role_data)
        if role_rights:
            conn.executemany(
                "INSERT INTO role_rights (role_name, object_name, right_name, file) VALUES (?, ?, ?, ?)",
                role_rights,
            )
            conn.commit()
            logger.info("Role rights: %d entries from %d roles", len(role_rights), len(set(r[0] for r in role_rights)))
            # v1.9.0: emit role_rights into metadata_references (Roles category)
            rr_refs = _role_rights_to_references(role_rights)
            if rr_refs:
                try:
                    conn.executemany(
                        "INSERT INTO metadata_references "
                        "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        rr_refs,
                    )
                except sqlite3.OperationalError:
                    pass

        # Level-4: file navigation index (.bsl/.mdo/.xml paths)
        file_paths_rows = descriptors["file_paths"]
        _insert_file_paths(conn, file_paths_rows)
        conn.commit()
        logger.info("File paths: %d entries", len(file_paths_rows))

        # FTS5 full-text search index for methods
        if build_fts:
            conn.execute("CREATE VIRTUAL TABLE methods_fts USING fts5(name, object_name, tokenize='trigram')")
            conn.execute(
                "INSERT INTO methods_fts(rowid, name, object_name) "
                "SELECT m.id, m.name, mod.object_name "
                "FROM methods m JOIN modules mod ON mod.id = m.module_id"
            )

        # Level-6: object synonyms (business-name search)
        if build_synonyms:
            synonyms = descriptors["synonyms"]
            if synonyms:
                conn.executemany(
                    "INSERT INTO object_synonyms (object_name, category, synonym, file) VALUES (?, ?, ?, ?)",
                    synonyms,
                )
                conn.commit()
                logger.info("Object synonyms: %d entries", len(synonyms))

        # Level-8: extension overrides
        override_rows = _collect_extension_overrides(base_path, conn, detection)
        if override_rows:
            conn.executemany(
                _EXTENSION_OVERRIDES_INSERT,
                override_rows,
            )
            conn.commit()
            logger.info("Extension overrides: %d entries", len(override_rows))
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("has_extension_overrides", "1" if override_rows else "0"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("extension_overrides_count", str(len(override_rows))),
        )

        # Level-9: form elements (handlers, commands, attributes)
        fe_rows: list[tuple] = []
        if build_metadata:
            conn.executescript(_FORM_ELEMENTS_SCHEMA)
            fe_rows, form_ref_rows = descriptors["forms"]
            if fe_rows:
                conn.executemany(_FORM_ELEMENTS_INSERT, fe_rows)
                logger.info("Form elements: %d entries", len(fe_rows))
            # v1.47.0: ссылки форм — после ссылок описателей, тем же разбором формы.
            _replace_form_refs(conn, form_ref_rows)
            # v1.50.0 (П7): запросы макетов СКД — собственный шаг, после ссылок описателей.
            _replace_template_query_refs(conn, descriptors["template_queries"])
            conn.commit()
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("has_form_elements", "1" if build_metadata else "0"),
        )
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("form_elements_count", str(len(fe_rows))),
        )

        # Level-11: object attributes and predefined items meta
        oa_count = len(md_tables.get("object_attributes", [])) if build_metadata else 0
        pi_count = len(md_tables.get("predefined_items", [])) if build_metadata else 0
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("object_attributes_count", str(oa_count)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("predefined_items_count", str(pi_count)),
        )

        # Detect custom prefixes from object names in index
        detected_prefixes = _detect_prefixes(conn)

        self._write_meta(
            conn,
            base_path,
            total_files,
            paths_hash,
            build_calls,
            build_metadata,
            config_meta,
            build_fts,
            detected_prefixes=detected_prefixes,
            file_paths_count=len(file_paths_rows),
            build_synonyms=build_synonyms,
        )

        # Save git HEAD commit so first update can use git fast path
        if _git_available(base_path):
            head = _git_head_sha(base_path)
            if head:
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    ("git_head_commit", head),
                )
                # Save dirty snapshot for dirty→clean detection.
                # Fresh build: no prior snapshot to preserve.
                repo_info = _git_repo_info(base_path)
                if repo_info:
                    _, pfx = repo_info
                    self._save_dirty_snapshot(conn, base_path, pfx, preserve_on_unreliable=False)
                conn.commit()

        # ANALYZE + VACUUM (best-effort) then clear the marker (success gate). conn is
        # closed by the caller (_build_locked) in a finally — M1.
        self._finalize_build_best_effort(conn)
        if fingerprint is not None:
            # v1.48.0: снимок входов (_index_snapshot) — после success gate, к только что записанному built_at.
            _publish_snapshot(conn, db_path, fingerprint.result())

        elapsed = time.time() - t0
        logger.info(
            "Index built: %d modules, %d methods, %d calls in %.1fs (%.0f files/sec)",
            bsl_stats.modules,
            bsl_stats.methods,
            bsl_stats.calls,
            elapsed,
            total_files / elapsed if elapsed > 0 else 0,
        )

        return db_path

    def update(self, base_path: str) -> dict:
        """Incremental update by mtime+size delta.

        Returns:
            dict with keys: added, changed, removed (counts).
        """
        db_path = get_index_db_path(base_path)
        if not db_path.exists():
            raise FileNotFoundError(f"Index not found: {db_path}")

        lock = _BuildLock(db_path)
        lock.acquire()
        conn = None
        # v1.51.0: признак крупной выгрузки (_large_sequential_warm) на время полного скана — его заводит ветка полного
        # скана _update_locked, снимает этот finally (и при исключении).
        operation = contextlib.ExitStack()
        try:
            # connect INSIDE the try (codex): a connect-time sqlite3.Error/OSError must
            # NOT leak the acquired lock — otherwise it stays in _active_locks and blocks
            # later builds/updates in the same process.
            conn = sqlite3.connect(str(db_path))  # M1: closed in finally
            return self._update_locked(base_path, db_path, conn, operation)
        finally:
            try:
                operation.close()
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                lock.release()

    def _update_locked(
        self,
        base_path: str,
        db_path: Path,
        conn: sqlite3.Connection,
        operation: contextlib.ExitStack | None = None,
    ) -> dict:
        """Internal update with lock held and the connection opened by the caller
        (M1: ``update()`` closes it in a finally). Existing explicit ``conn.close()``
        calls before each return remain (idempotent double-close — the safety net only
        fires on an exception path).

        ``operation`` (v1.51.0) — стек вызывающего на время операции: ветка полного скана крупной выгрузки кладёт туда
        признак ``_large_sequential_warm``, а вызывающий закрывает его в своём ``finally``. ``None`` — без него."""
        t0 = time.time()
        base = Path(base_path)

        conn.row_factory = sqlite3.Row
        # v1.48.0: снимок входов — в память и с диска ДО первой записи любой ветки: прерванная операция оставляет
        # только промах кеша. Не удалился — ошибка до изменений БД. Публикует новый только полный скан.
        snapshot = load_snapshot(db_path)
        remove_snapshot(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")

        # Recovery: a prior in-place build left build_in_progress=1 → meta/tables are
        # untrustworthy. Do NOT increment a partial index — full rebuild (mirrors the
        # schema-upgrade branch below: close conn → self.build → same return shape).
        # Recover the intended build options only if ALL FOUR has_* are present AND
        # valid 0/1 (codex round 6/18); otherwise full-feature + warning.
        bip_row = conn.execute("SELECT value FROM index_meta WHERE key = 'build_in_progress'").fetchone()
        if bip_row is not None and bip_row["value"] == "1":
            opt_flags: dict[str, bool] = {}
            valid = True
            for key in ("has_calls", "has_metadata", "has_fts", "has_synonyms"):
                row = conn.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
                if row is None or row["value"] not in ("0", "1"):
                    valid = False
                    break
                opt_flags[key] = row["value"] == "1"
            if not valid:
                logger.warning("update: incomplete prior build lacks valid has_* options → full-feature rebuild")
                opt_flags = {"has_calls": True, "has_metadata": True, "has_fts": True, "has_synonyms": True}
            bsl_files = sorted(base.rglob("*.bsl"))
            conn.close()
            self.build(
                base_path,
                build_calls=opt_flags["has_calls"],
                build_metadata=opt_flags["has_metadata"],
                build_fts=opt_flags["has_fts"],
                build_synonyms=opt_flags["has_synonyms"],
            )
            return {
                "added": len(bsl_files),
                "changed": 0,
                "removed": 0,
                "git_fast_path": False,
                "rebuild_reason": "incomplete prior build",
            }

        # Read build settings from meta
        meta_row = conn.execute("SELECT value FROM index_meta WHERE key = 'has_calls'").fetchone()
        build_calls = meta_row is not None and meta_row["value"] == "1"

        meta_row = conn.execute("SELECT value FROM index_meta WHERE key = 'has_metadata'").fetchone()
        has_metadata = meta_row is not None and meta_row["value"] == "1"

        meta_row = conn.execute("SELECT value FROM index_meta WHERE key = 'has_fts'").fetchone()
        has_fts = meta_row is not None and meta_row["value"] == "1"

        # has_synonyms: default=True when key missing (v6→v7 migration)
        meta_row = conn.execute("SELECT value FROM index_meta WHERE key = 'has_synonyms'").fetchone()
        has_synonyms = meta_row is None or meta_row["value"] == "1"

        # Schema upgrades that add code-derived tables/columns (regions/
        # module_headers in v8, metadata_code_usages in v13, calls.callee_key in
        # v14) cannot be back-filled incrementally — they require a one-time full
        # rebuild that recreates the schema. Threshold = newest such version.
        # NB: a plain version bump without this forced rebuild would route v13
        # DBs into the version-mismatch full *scan* below, which INSERTs into the
        # OLD schema (no callee_key column) and fails — so the rebuild is required.
        #
        # v15 — миграция СОДЕРЖИМОГО, а не схемы, но механизм тот же: полный СКАН
        # считает дельту по mtime/size и нетронутые модули не перечитывает, поэтому
        # без подъёма порога старые methods / register_movements / form_elements /
        # metadata_references пережили бы бамп вместе с призраками из комментариев.
        #
        # v16 — шесть новых таблиц и три новые колонки, ПРОИЗВОДНЫЕ ОТ XML. Порог
        # обязан подняться до 16 именно поэтому: `update` перечитывает XML-таблицы
        # только при изменении самих XML, а они не менялись — без полной пересборки
        # event_subscriptions.source_type_sets, role_flags, common_module_props,
        # constants, templates и declared_register_records остались бы пустыми, и
        # `index info` отрапортовал бы успех.
        #
        # v17 — две колонки `calls` (callee_via, call_kind) и новые рёбра/ключи графа
        # (уровень manager, члены цепочки, запуски по имени); плюс содержимое `methods`
        # (сигнатуры длиннее 20 строк), `module_headers` (шапка под лицензией) и
        # `metadata_references` (типы параметров команд объектов EDT), которое инкрементом
        # не перечитывается: нетронутые модули и XML дельта полного скана не видит.
        #
        # v18 — всё производное от НЕИЗМЕННЫХ исходников: перехваты событий и команд форм
        # расширений (две колонки `extension_overrides`), реквизиты и ссылки описателей вне шести
        # категорий и объектов CF без каталога, ссылки форм, журналов, критериев, связующих свойств,
        # подписок на определяемый тип, команд объектов CF и типов-наборов, виды `metadata`/`form` и
        # член менеджера в `metadata_code_usages`, вызовы через перенос строки, движения таблиц БГУ и
        # делегата модуля объекта, `use` заданий EDT, объекты без синонима. Полный скан по mtime/size
        # их не перечитал бы.
        #
        # v19 (v1.50.0) — снова производные НЕИЗМЕННЫХ исходников: цели ссылок состава подсистем, прав ролей,
        # состава ФО и основной таблицы формы — объект любого из 47 видов (канонизатор ссылки на объект), строки
        # прав и состава ФО — на объект, а не на путь члена; новые виды `common_attribute_content` и
        # `template_query`, ссылки разделения общих реквизитов. Полный скан по mtime/size их не перечитал бы.
        meta_row = conn.execute("SELECT value FROM index_meta WHERE key = 'builder_version'").fetchone()
        old_version = int(meta_row["value"]) if meta_row else 0
        if old_version < 19:
            # Need disk scan for the return count
            bsl_files = sorted(base.rglob("*.bsl"))
            logger.info(
                "Upgrading index v%d → v%d: full rebuild required for code-derived tables",
                old_version,
                BUILDER_VERSION,
            )
            conn.close()
            self.build(
                base_path,
                build_calls=build_calls,
                build_metadata=has_metadata,
                build_fts=has_fts,
                build_synonyms=has_synonyms,
            )
            return {
                "added": len(bsl_files),
                "changed": 0,
                "removed": 0,
                "git_fast_path": False,
                "rebuild_reason": f"schema upgrade v{old_version}->{BUILDER_VERSION}",
            }

        # Self-heal perf indexes (idx_calls_callee_short, idx_meth_module) on EVERY
        # v14+ update (no-op, metadata-only, git-fast, full-scan all pass this
        # point). Unconditional — NOT under `if bsl_changed:` — so a v14 DB built
        # before an index existed gets it even on a no-op update (Codex round-3).
        # Build paths already have them via _SCHEMA_SQL. old_version >= 14 is
        # guaranteed here (the < 14 branch above returned), so the tables have
        # their final v14 shape.
        with conn:
            self._ensure_callee_short_index(conn)
            self._ensure_meth_module_index(conn)
            # Guarantee calls.callee_key exists before the delta-independent
            # re-resolve migration below (the BSL-delta branches do this too, but
            # the once-migration runs even on a no-op update).
            self._ensure_callee_key_column(conn)

        # One-time in-place cleanup of bare-global call noise for legacy indexes
        # built before the extraction filter existed. Idempotent (meta flag),
        # runs only on update/build — never on read-only rlm_start. Placed AFTER
        # the schema-upgrade early return (rebuild is already clean) but BEFORE
        # fast-path / full-scan branching so it fires regardless of BSL delta.
        purged = self._purge_call_noise_once(conn)
        if purged:
            logger.info(
                "Purged %d bare-global noise rows from calls (legacy index migration)",
                purged,
            )

        # One-time GLOBAL re-resolve of qualified callee_key for legacy v14 indexes
        # that accumulated drift before the per-delta re-resolve existed. Idempotent
        # (meta flag), delta-independent (same rationale as the noise purge above),
        # no schema change. Per-delta re-resolve below prevents NEW drift going forward.
        reresolved = self._reresolve_qualified_callers_once(conn)
        if reresolved:
            logger.info(
                "Re-resolved %d stale qualified callee_key (legacy index migration)",
                reresolved,
            )

        # --- Git fast path attempt ---
        version_mismatch = old_version != BUILDER_VERSION and old_version >= 8
        # A previously-unreliable dirty snapshot means uncommitted changes may
        # never have been indexed → force a correct full scan to catch up.
        unreliable_row = conn.execute("SELECT value FROM index_meta WHERE key = 'git_dirty_unreliable'").fetchone()
        prev_unreliable = unreliable_row is not None and unreliable_row["value"] == "1"
        force_full_scan = version_mismatch or prev_unreliable
        fallback_reason = ""
        # A git-tracked index (stored commit present) — used to flag a
        # suspiciously high dirty ratio in the full-scan branch as a probable EOL
        # mismatch rather than silent slowness. Read from meta (cheap, no git
        # call) so it also covers the version-mismatch / prev-unreliable paths.
        stored_commit_row = conn.execute("SELECT value FROM index_meta WHERE key = 'git_head_commit'").fetchone()
        stored_commit = stored_commit_row["value"] if stored_commit_row else None
        git_tracked = stored_commit is not None

        if not force_full_scan:
            if stored_commit and _git_available(base_path):
                repo_info = _git_repo_info(base_path)
                if repo_info:
                    git_root, prefix = repo_info
                    git_head = _git_head_sha(base_path)
                    # The stored commit only has to EXIST — ancestry is not required
                    # (tree diff, see _git_changed_files). A rebased / amended /
                    # force-pushed stored commit therefore keeps the fast path. Only a
                    # commit git confirms as absent is "stored commit missing"; a failed
                    # check (None: timeout, corrupt object, ...) stays "git error".
                    stored_commit_exists = _git_commit_exists(base_path, stored_commit)
                    git_result = _git_changed_files(base_path, stored_commit, prefix) if stored_commit_exists else None

                    if stored_commit_exists is False:
                        fallback_reason = "stored commit missing"
                    elif git_result is None or git_head is None:
                        fallback_reason = "git error" if git_result is None else "head sha error"
                    elif git_result.unreliable_reason is not None:
                        # Best-effort detection timed out — the change set is
                        # partial and must NOT be trusted. Fall through to a full
                        # scan; the unreliable flag is (re)persisted there.
                        fallback_reason = git_result.unreliable_reason
                    else:
                        git_changed = git_result.paths
                        # Merge previously-dirty files into delta
                        stored_dirty_row = conn.execute(
                            "SELECT value FROM index_meta WHERE key = 'git_dirty_paths'"
                        ).fetchone()
                        if stored_dirty_row:
                            prev_dirty = set(json.loads(stored_dirty_row["value"]))
                            git_changed |= prev_dirty

                        # v1.48.0: dirty-снимок конца операции — из начального набора, если каталог индекса вне
                        # рабочего дерева (иначе файлы самой БД попали бы в untracked и наборы разошлись бы).
                        reusable_dirty = (
                            _GitDirtyResult(git_result.dirty)
                            if git_result.dirty is not None and not _path_inside(db_path, git_root)
                            else None
                        )
                        noop = not git_changed
                        delta = self._update_git_fast(
                            conn,
                            base_path,
                            base,
                            git_changed,
                            git_head,
                            prefix,
                            build_calls,
                            has_metadata,
                            has_fts,
                            has_synonyms,
                            reusable_dirty,
                        )
                        conn.commit()
                        # v1.48.0: no-op (пустая дельта) данных таблиц не меняет — статистику планировщика при
                        # уже собранной не пересчитываем; любая дельта — ANALYZE, как прежде.
                        if not (noop and _planner_stats_present(conn)):
                            conn.execute("ANALYZE")
                        conn.close()
                        elapsed = time.time() - t0
                        logger.info("Git fast path update done in %.1fs", elapsed)
                        return {**delta, "git_fast_path": True, "git_fallback_reason": None}
                else:
                    fallback_reason = "repo info error"
            elif not stored_commit:
                fallback_reason = "no stored commit"
            else:
                fallback_reason = "no git"
        elif version_mismatch:
            fallback_reason = "builder version mismatch"
        else:  # prev_unreliable
            fallback_reason = "prev dirty unreliable"

        if fallback_reason:
            logger.info("Git fast path unavailable (%s), using full scan", fallback_reason)

        # Полный скан перечитывает все описатели подряд (метаданные, синонимы, права, формы), и на холодном кеше файлов
        # (после загрузки ОС или обновления сигнатур антивируса) одни метаданные крупной ERP-конфигурации шли минуты
        # (замер: 511 с против 31 с на тёплом). v1.51.0: фонового прогрева описателей координатора (v1.47.0) больше нет —
        # задачи сборщиков греют свои файлы сами, на окно вперёд (_WarmAhead): в воркере и — у крупной выгрузки — в
        # этом потоке, когда задачи пула исполняются здесь (последовательный режим, признак снимает `update()`).
        if operation is not None and _large_export(base_path):
            operation.enter_context(_large_sequential_warm())

        # --- Fallback: full scan (original logic) ---
        bsl_files = sorted(base.rglob("*.bsl"))
        disk_files: dict[str, Path] = {}
        for fp in bsl_files:
            rel = fp.relative_to(base).as_posix()
            disk_files[rel] = fp

        # Existing modules in DB
        db_modules: dict[str, dict] = {}
        for row in conn.execute("SELECT id, rel_path, mtime, size FROM modules"):
            db_modules[row["rel_path"]] = {
                "id": row["id"],
                "mtime": row["mtime"],
                "size": row["size"],
            }

        # Compute delta
        disk_set = set(disk_files.keys())
        db_set = set(db_modules.keys())

        added_paths = disk_set - db_set
        removed_paths = db_set - disk_set
        common_paths = disk_set & db_set

        changed_paths: set[str] = set()
        for rel in common_paths:
            fp = disk_files[rel]
            try:
                st = fp.stat()
                db_info = db_modules[rel]
                if abs(st.st_mtime - db_info["mtime"]) > 1.0 or st.st_size != db_info["size"]:
                    changed_paths.add(rel)
            except OSError:
                changed_paths.add(rel)

        # EOL-mismatch heuristic: in a git repo a full scan that finds most
        # tracked modules "changed" by size/mtime almost always means the index
        # was built with LF but the work-tree is CRLF (or vice-versa). Surface
        # the likely cause instead of letting it look like silent slowness.
        if git_tracked and len(common_paths) >= 20 and len(changed_paths) > 0.5 * len(common_paths):
            logger.warning(
                "Suspiciously high dirty ratio (%d/%d modules changed): possible EOL mismatch "
                "(index LF vs worktree CRLF). Consider normalizing line endings via "
                ".gitattributes (* text=auto eol=lf) or core.autocrlf so git can skip rehashing.",
                len(changed_paths),
                len(common_paths),
            )

        to_remove = removed_paths | changed_paths
        to_add = added_paths | changed_paths

        logger.info(
            "Incremental update: %d added, %d changed, %d removed",
            len(added_paths),
            len(changed_paths),
            len(removed_paths),
        )

        bsl_changed = bool(to_remove or to_add)

        # v1.48.0: коллекторы описателей полного скана и разбор BSL дельты — задачи одного пула процессов (крупная
        # выгрузка), раньше любой записи: сбой коллектора не оставляет полуобновлённого индекса. Последовательно —
        # те же функции в координаторе. Порядок записи ниже прежний.
        # v1.48.0: домены описателей, чьи входы по СОДЕРЖИМОМУ (хеш) совпали со снимком прошлой сборки или полного
        # скана, не перечитываются; без снимка — прежний полный объём (и снимок для следующего раза).
        # Детект соседних конфигураций — один на полный скан: дайджест перехватов и сами перехваты.
        detection = _ExtensionDetection(base_path)
        digests = _input_digests(
            base_path, build_metadata=has_metadata, build_synonyms=has_synonyms, detection=detection
        )
        skip = _skipped_domains(snapshot if _snapshot_binds(snapshot, conn) else None, digests, conn, bsl_changed)
        if skip:
            logger.info("Full scan: descriptor domains unchanged by content, not re-read: %s", ", ".join(sorted(skip)))
        add_paths = [disk_files[rel] for rel in sorted(to_add) if rel in disk_files]
        # Процессы — только под крупную работу: BSL-дельта больше порога или коллекторы описателей крупной выгрузки.
        # No-op (домены пропущены, дельты нет) оставляет навигацию и уровень конфигурации — их старт пула не окупает.
        heavy = {"rights"}
        if has_metadata:
            heavy |= {"metadata", "forms", "template_queries"}
        if has_synonyms:
            heavy.add("synonyms")
        collectors_due = bool(heavy - skip) and len(bsl_files) > _PARALLEL_MIN_BSL_FILES
        workers, _workers_source = resolve_index_workers()
        if len(add_paths) <= _PARALLEL_MIN_BSL_FILES and not collectors_due:
            workers = 1
        results: list[FileResult] = []
        with IndexTaskPool(workers, label="update") as pool:
            jobs = _submit_descriptor_jobs(
                pool, base_path, build_metadata=has_metadata, build_synonyms=has_synonyms, skip=skip
            )
            for blob in pool.map_ordered(
                _parse_bsl_batch,
                ((batch, base_path, build_calls) for batch in bsl_batches(add_paths, pool.workers)),
                window=4 * pool.workers,
            ):
                results.extend(pickle.loads(blob))
            descriptors = _descriptor_results(pool, jobs)

        # Process BSL delta (modules, methods, calls, movements)
        if bsl_changed:
            # Casefolded names of common modules touched by this delta — drives the
            # per-delta re-resolve of qualified callee_key on UNCHANGED callers.
            # NEW names from results; OLD names queried from the DB before delete.
            changed_common_cf: set[str] = {
                r.info.object_name.casefold()
                for r in results
                if r.info.category == "CommonModules" and r.info.module_type == "Module" and r.info.object_name
            }
            # v17: то же для уровня manager — пары (категория, casefold(объект)) модулей
            # менеджеров дельты. Оба перехода неоднозначности (появился второй модуль /
            # исчез) покрываются этим же множеством.
            changed_managers: set[tuple[str, str]] = _changed_manager_pairs(results)

            with conn:
                # Delete old data for removed + changed
                if to_remove:
                    # metadata_code_usages has no module_id index (weight) — batch
                    # delete by chunk to stay under the SQLite variable limit.
                    removed_ids = [db_modules[rel]["id"] for rel in to_remove if rel in db_modules]
                    # Old common-module names for the call-graph re-resolve — only
                    # needed when calls are built; chunk to stay under the SQLite
                    # variable limit (like the metadata_code_usages delete below).
                    if build_calls and removed_ids:
                        _collect_removed_resolution_targets(conn, removed_ids, changed_common_cf, changed_managers)
                    for chunk in _chunked(removed_ids):
                        placeholders = ",".join("?" * len(chunk))
                        try:
                            conn.execute(
                                f"DELETE FROM metadata_code_usages WHERE module_id IN ({placeholders})",
                                chunk,
                            )
                        except sqlite3.OperationalError:
                            pass  # table may not exist in pre-v13 index
                    for rel in to_remove:
                        mod_info = db_modules.get(rel)
                        if mod_info is None:
                            continue
                        mod_id = mod_info["id"]
                        method_ids = [
                            row[0] for row in conn.execute("SELECT id FROM methods WHERE module_id = ?", (mod_id,))
                        ]
                        if method_ids:
                            placeholders = ",".join("?" * len(method_ids))
                            conn.execute(
                                f"DELETE FROM calls WHERE caller_id IN ({placeholders})",
                                method_ids,
                            )
                            if has_fts:
                                conn.execute(
                                    f"DELETE FROM methods_fts WHERE rowid IN ({placeholders})",
                                    method_ids,
                                )
                        conn.execute("DELETE FROM methods WHERE module_id = ?", (mod_id,))
                        # Clean up regions and module_headers (no FK cascade)
                        try:
                            conn.execute("DELETE FROM regions WHERE module_id = ?", (mod_id,))
                        except sqlite3.OperationalError:
                            pass  # table may not exist in v7 index
                        try:
                            conn.execute("DELETE FROM module_headers WHERE module_id = ?", (mod_id,))
                        except sqlite3.OperationalError:
                            pass  # table may not exist in v7 index
                        conn.execute("DELETE FROM modules WHERE id = ?", (mod_id,))

                # Insert new data
                self._ensure_callee_key_column(conn)
                self._bulk_insert(conn, results, build_calls)
                # Re-resolve qualified callee_key on unchanged callers of common
                # modules / manager modules touched by this delta (keeps update ≡ build).
                if build_calls:
                    self._reresolve_qualified_callers(conn, changed_common_cf, changed_managers)
                self._refresh_call_resolution_stats(conn)

                # Update FTS for newly inserted methods
                if has_fts and results:
                    new_rel_paths = [r.info.relative_path for r in results]
                    placeholders = ",".join("?" * len(new_rel_paths))
                    conn.execute(
                        f"INSERT INTO methods_fts(rowid, name, object_name) "
                        f"SELECT m.id, m.name, mod.object_name "
                        f"FROM methods m JOIN modules mod ON mod.id = m.module_id "
                        f"WHERE mod.rel_path IN ({placeholders})",
                        new_rel_paths,
                    )

                # Update register_movements for changed/added Document modules
                # `or to_remove`: при ЧИСТОМ удалении модуля results пуст, и прежний
                # guard `if results:` оставлял его движения в таблице сиротами навсегда.
                if results or to_remove:
                    # Удаление идёт по ФАЙЛУ, а не по имени документа. Удаление по
                    # document_name сносило строки ОБОИХ модулей документа, а
                    # восстанавливались только строки переобработанного: правка
                    # ObjectModule стирала erp_mechanism/manager_table/adapted/manager_code
                    # из НЕтронутого ManagerModule и наоборот. Дефект пре-существующий
                    # (воспроизводится и на источниках v14), но с появлением manager_code
                    # он стал массовым: у большинства документов с записью из менеджера
                    # есть и ObjectModule. `to_remove` = removed | changed, поэтому
                    # удалённый модуль тоже чистится, а нетронутый сосед остаётся цел.
                    stale_files = set(to_remove) | {r.info.relative_path for r in results}
                    for stale_rel in stale_files:
                        try:
                            conn.execute(
                                "DELETE FROM register_movements WHERE file = ?",
                                (stale_rel,),
                            )
                        except sqlite3.OperationalError:
                            pass
                    # Каталог регистров считаем ОДИН раз перед циклом (тот же фильтр,
                    # что и на полной сборке — иначе инкремент вернул бы мусорные имена).
                    known_registers = _known_register_names(base)
                    new_movements, _dropped = _movement_rows_for_insert(results, known_registers)
                    if new_movements:
                        conn.executemany(_MOVEMENTS_INSERT_SQL, new_movements)

                # Update meta
                new_paths_hash = _paths_hash(sorted(disk_files.keys()))
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    ("bsl_count", str(len(disk_files))),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    ("paths_hash", new_paths_hash),
                )

        # v17: фоновые рёбра зависят и от ОПИСАТЕЛЕЙ (реквизит формы/объекта, предопределённый
        # элемент затеняют голову обёртки или делают переменную-адресат нелокальной) — при
        # неизменном BSL. Дельта описателей — по снимку file_paths (размер и mtime каждого
        # .xml/.mdo, он еще прежний: пересобирается ниже из тех же свежих строк); у `.form` EDT
        # снимка нет, такие формы перепроверяются всегда. В обоих случаях — только модули с
        # маркером запуска. Гейт — build-опция графа, а не has_metadata: контекст читается живьём.
        fresh_file_paths: list[tuple] | None = None
        if build_calls:
            fresh_file_paths = descriptors["file_paths"]
            with conn:
                self._ensure_callee_key_column(conn)
                owners = _descriptor_delta_owners(conn, fresh_file_paths)
                launch_mods = _launch_context_dependent_modules(conn, owners, set(to_add), untracked_forms=True)
                if _refresh_launch_rows(conn, base_path, launch_mods):
                    self._refresh_call_resolution_stats(conn)

        # Refresh Level-1 metadata (config version may have changed)
        config_meta = descriptors["config_meta"]
        for key, value in config_meta.items():
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                (key, value),
            )

        # Level-13: reverse code-usages table (code-derived, built regardless of
        # metadata). Defensive create — a pre-v13 index would have been fully
        # rebuilt above (old_version < 13), so this only guards same-version DBs.
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS metadata_code_usages ("
            "id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL REFERENCES modules(id), "
            "object_ref TEXT NOT NULL, object_ref_key TEXT NOT NULL, "
            "member_path TEXT, usage_kind TEXT NOT NULL, line INTEGER);\n"
            "CREATE INDEX IF NOT EXISTS idx_mcu_ref ON metadata_code_usages(object_ref_key);\n"
        )

        # Refresh Level-2 metadata if originally built with metadata
        if has_metadata:
            # Ensure tables exist (in case of schema upgrade)
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS event_subscriptions ("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL, synonym TEXT, "
                "event TEXT, handler_module TEXT, handler_procedure TEXT, "
                "source_types TEXT, source_count INTEGER, file TEXT, "
                "source_type_sets TEXT);\n"
                "CREATE TABLE IF NOT EXISTS scheduled_jobs ("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL, synonym TEXT, "
                "method_name TEXT, handler_module TEXT, handler_procedure TEXT, "
                "use INTEGER DEFAULT 1, predefined INTEGER DEFAULT 0, "
                "restart_count INTEGER DEFAULT 0, restart_interval INTEGER DEFAULT 0, file TEXT);\n"
                "CREATE TABLE IF NOT EXISTS functional_options ("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL, synonym TEXT, "
                "location TEXT, content TEXT, file TEXT);\n"
                "CREATE TABLE IF NOT EXISTS enum_values ("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL, synonym TEXT, "
                "values_json TEXT NOT NULL, source_file TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_enum_name ON enum_values(name COLLATE NOCASE);\n"
                "CREATE TABLE IF NOT EXISTS subsystem_content ("
                "id INTEGER PRIMARY KEY, subsystem_name TEXT NOT NULL, "
                "subsystem_synonym TEXT, object_ref TEXT NOT NULL, file TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_sc_object ON subsystem_content(object_ref COLLATE NOCASE);\n"
                "CREATE INDEX IF NOT EXISTS idx_sc_subsystem ON subsystem_content(subsystem_name COLLATE NOCASE);\n"
            )
            # Level-5 integration tables (schema upgrade v5→v6)
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS http_services ("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                "root_url TEXT NOT NULL, templates_json TEXT NOT NULL, "
                "file TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_hs_name ON http_services(name COLLATE NOCASE);\n"
                "CREATE TABLE IF NOT EXISTS web_services ("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                "namespace TEXT NOT NULL, operations_json TEXT NOT NULL, "
                "file TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_ws_name ON web_services(name COLLATE NOCASE);\n"
                "CREATE TABLE IF NOT EXISTS xdto_packages ("
                "id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
                "namespace TEXT NOT NULL, types_json TEXT NOT NULL, "
                "file TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_xp_name ON xdto_packages(name COLLATE NOCASE);\n"
                "CREATE INDEX IF NOT EXISTS idx_xp_ns ON xdto_packages(namespace);\n"
            )
            # Level-11: object_attributes and predefined_items (schema upgrade)
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS object_attributes ("
                "id INTEGER PRIMARY KEY, "
                "object_name TEXT NOT NULL, category TEXT NOT NULL, "
                "attr_name TEXT NOT NULL, attr_synonym TEXT, "
                "attr_type TEXT, attr_kind TEXT NOT NULL, "
                "ts_name TEXT, source_file TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_oa_object ON object_attributes(object_name COLLATE NOCASE);\n"
                "CREATE INDEX IF NOT EXISTS idx_oa_attr ON object_attributes(attr_name COLLATE NOCASE);\n"
                "CREATE INDEX IF NOT EXISTS idx_oa_category ON object_attributes(category);\n"
                "CREATE TABLE IF NOT EXISTS predefined_items ("
                "id INTEGER PRIMARY KEY, "
                "object_name TEXT NOT NULL, category TEXT NOT NULL, "
                "item_name TEXT NOT NULL, item_synonym TEXT, "
                "item_code TEXT, types_json TEXT, "
                "is_folder INTEGER DEFAULT 0, source_file TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_pi_object ON predefined_items(object_name COLLATE NOCASE);\n"
                "CREATE INDEX IF NOT EXISTS idx_pi_item ON predefined_items(item_name COLLATE NOCASE);\n"
                "CREATE INDEX IF NOT EXISTS idx_pi_synonym ON predefined_items(item_synonym COLLATE NOCASE);\n"
            )
            # Level-12 (v1.9.0): metadata_references + 3 specialised tables
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS metadata_references ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "source_object TEXT NOT NULL, source_category TEXT NOT NULL, "
                "ref_object TEXT NOT NULL, ref_kind TEXT NOT NULL, "
                "used_in TEXT NOT NULL, path TEXT NOT NULL, line INTEGER);\n"
                "CREATE INDEX IF NOT EXISTS idx_mref_ref      ON metadata_references(ref_object);\n"
                "CREATE INDEX IF NOT EXISTS idx_mref_src      ON metadata_references(source_object);\n"
                "CREATE INDEX IF NOT EXISTS idx_mref_kind     ON metadata_references(ref_kind);\n"
                "CREATE INDEX IF NOT EXISTS idx_mref_category ON metadata_references(source_category);\n"
                "CREATE TABLE IF NOT EXISTS exchange_plan_content ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "plan_name TEXT NOT NULL, object_ref TEXT NOT NULL, "
                "auto_record INTEGER NOT NULL, path TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_epc_plan ON exchange_plan_content(plan_name);\n"
                "CREATE INDEX IF NOT EXISTS idx_epc_ref  ON exchange_plan_content(object_ref);\n"
                "CREATE TABLE IF NOT EXISTS defined_types ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "name TEXT NOT NULL, type_refs_json TEXT NOT NULL, path TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_dt_name ON defined_types(name);\n"
                "CREATE TABLE IF NOT EXISTS characteristic_types ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "pvh_name TEXT NOT NULL, type_refs_json TEXT NOT NULL, path TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_ct_pvh ON characteristic_types(pvh_name);\n"
            )
            if "metadata" not in skip:
                # v1.48.0: _insert_metadata_tables стирает ВСЕ строки metadata_references; ссылки доменов, которые
                # этот скан не перечитывает (формы, права), возвращаются: формы — сохранёнными строками, права —
                # из итоговой role_rights (как у выборочного git-пути).
                kept_form_refs = _form_ref_rows(conn) if "forms" in skip else []
                # v1.50.0 (П7): строки запросов СКД неизменного домена — тем же путём, что строки форм.
                kept_template_refs = _template_query_ref_rows(conn) if "template_queries" in skip else []
                md_tables = descriptors["metadata"]
                _insert_metadata_tables(conn, md_tables)
                if kept_form_refs:
                    _insert_ref_rows(conn, kept_form_refs)
                if kept_template_refs:
                    _insert_ref_rows(conn, kept_template_refs)
                if "rights" in skip:
                    _rebuild_role_rights_refs(conn)
                # Update meta counts for new tables
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    ("object_attributes_count", str(len(md_tables.get("object_attributes", [])))),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    ("predefined_items_count", str(len(md_tables.get("predefined_items", [])))),
                )

        # Level-6: object synonyms (schema upgrade v6→v7, full refresh)
        if has_synonyms:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS object_synonyms ("
                "id INTEGER PRIMARY KEY, object_name TEXT NOT NULL, "
                "category TEXT NOT NULL, synonym TEXT NOT NULL, "
                "file TEXT NOT NULL);\n"
                "CREATE INDEX IF NOT EXISTS idx_synonyms_object "
                "ON object_synonyms(object_name COLLATE NOCASE);\n"
                "CREATE INDEX IF NOT EXISTS idx_synonyms_synonym "
                "ON object_synonyms(synonym COLLATE NOCASE);\n"
            )
            if "synonyms" not in skip:
                conn.execute("DELETE FROM object_synonyms")
                synonyms = descriptors["synonyms"]
                if synonyms:
                    conn.executemany(
                        "INSERT INTO object_synonyms (object_name, category, synonym, file) VALUES (?, ?, ?, ?)",
                        synonyms,
                    )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("has_synonyms", "1"),
            )

        # Refresh role_rights (full rebuild — cheap, ~346K entries in ~2s)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS role_rights ("
            "id INTEGER PRIMARY KEY, role_name TEXT NOT NULL, "
            "object_name TEXT NOT NULL, right_name TEXT NOT NULL, file TEXT);\n"
            "CREATE INDEX IF NOT EXISTS idx_rr_object ON role_rights(object_name COLLATE NOCASE);\n"
        )
        if "rights" not in skip:
            conn.execute("DELETE FROM role_rights")
            _role_data = descriptors["roles"]
            role_rights = _role_data.rights
            _insert_role_flags(conn, _role_data)
            if role_rights:
                conn.executemany(
                    "INSERT INTO role_rights (role_name, object_name, right_name, file) VALUES (?, ?, ?, ?)",
                    role_rights,
                )
            # v1.9.0: refresh role_rights subset of metadata_references
            try:
                conn.execute("DELETE FROM metadata_references WHERE source_category = 'Roles'")
            except sqlite3.OperationalError:
                pass
            if role_rights:
                _insert_role_rights_refs(conn, role_rights)

        # Refresh file_paths (full rebuild — cheap for 30-50K files)
        file_paths_rows = descriptors["file_paths"]
        # Ensure table exists (schema upgrade v4→v5)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS file_paths ("
            "id INTEGER PRIMARY KEY, rel_path TEXT NOT NULL UNIQUE, "
            "extension TEXT NOT NULL, dir_path TEXT NOT NULL, "
            "filename TEXT NOT NULL, depth INTEGER NOT NULL, "
            "size INTEGER, mtime REAL);\n"
            "CREATE INDEX IF NOT EXISTS idx_fp_ext ON file_paths(extension);\n"
            "CREATE INDEX IF NOT EXISTS idx_fp_dir ON file_paths(dir_path);\n"
            "CREATE INDEX IF NOT EXISTS idx_fp_filename ON file_paths(filename COLLATE NOCASE);\n"
            "CREATE INDEX IF NOT EXISTS idx_fp_depth ON file_paths(depth);\n"
        )
        _apply_file_paths(conn, file_paths_rows)
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("file_paths_count", str(len(file_paths_rows))),
        )

        # Recalculate detected_prefixes (may change after objects added/removed)
        detected_prefixes = _detect_prefixes(conn)
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("detected_prefixes", json.dumps(detected_prefixes, ensure_ascii=False)),
        )

        # Level-8: extension overrides (schema upgrade v8→v9, full refresh)
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS extension_overrides ("
            "id INTEGER PRIMARY KEY, "
            "object_name TEXT NOT NULL, "
            "source_path TEXT NOT NULL DEFAULT '', "
            "source_module_id INTEGER, "
            "target_method TEXT NOT NULL, "
            "target_method_line INTEGER, "
            "annotation TEXT NOT NULL, "
            "extension_name TEXT NOT NULL, "
            "extension_purpose TEXT, "
            "extension_method TEXT, "
            "extension_root TEXT NOT NULL, "
            "ext_module_path TEXT NOT NULL, "
            "ext_line INTEGER, "
            "form_item TEXT, "
            "form_event TEXT);\n"
            "CREATE INDEX IF NOT EXISTS idx_eo_object ON extension_overrides(object_name COLLATE NOCASE);\n"
            "CREATE INDEX IF NOT EXISTS idx_eo_method ON extension_overrides(target_method COLLATE NOCASE);\n"
            "CREATE INDEX IF NOT EXISTS idx_eo_source ON extension_overrides(source_module_id);\n"
            "CREATE INDEX IF NOT EXISTS idx_eo_ext ON extension_overrides(extension_name COLLATE NOCASE);\n"
        )
        if "overrides" not in skip:
            conn.execute("DELETE FROM extension_overrides")
            override_rows = _collect_extension_overrides(base_path, conn, detection)
            if override_rows:
                conn.executemany(
                    _EXTENSION_OVERRIDES_INSERT,
                    override_rows,
                )
                logger.info("Extension overrides: %d entries", len(override_rows))
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("has_extension_overrides", "1" if override_rows else "0"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("extension_overrides_count", str(len(override_rows))),
            )

        # Level-9: form elements (schema upgrade v9→v10, full refresh)
        if has_metadata and "forms" not in skip:
            conn.executescript(_FORM_ELEMENTS_SCHEMA)
            conn.execute("DELETE FROM form_elements")
            fe_rows, form_ref_rows = descriptors["forms"]
            if fe_rows:
                conn.executemany(_FORM_ELEMENTS_INSERT, fe_rows)
                logger.info("Form elements: %d entries", len(fe_rows))
            # v1.47.0: ссылки форм — вместе с form_elements (DELETE по видам форм и вставка).
            _replace_form_refs(conn, form_ref_rows)
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("has_form_elements", "1"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("form_elements_count", str(len(fe_rows))),
            )
        # v1.50.0 (П7): запросы макетов СКД — собственный шаг (домен перечитан); неизменный — строки сохранены выше.
        if has_metadata and "template_queries" not in skip:
            _replace_template_query_refs(conn, descriptors["template_queries"])

        # Bump builder_version to current
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("builder_version", str(BUILDER_VERSION)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("version", str(BUILDER_VERSION)),
        )
        # v1.46.0: `built_at` — момент сверки индекса с исходниками. Полный скан сверил всё и без `.bsl`-дельты
        # (правка только описателей: роль, подписка) — `built_at` пишется всегда, как у git-быстрого пути и сборки.
        # Прежде — только при изменённых `.bsl`, и предупреждение старта о составе категорий
        # (`categories_changed_since`) после такого `update` повторялось, а возраст индекса не сбрасывался.
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("built_at", str(time.time())),
        )

        # Save git_head_commit on fallback so NEXT update can use git fast path.
        # The full scan already made the index correct; here we only refresh the
        # dirty snapshot. If the snapshot can't be captured reliably, keep the
        # previous good one (preserve_on_unreliable) and raise the flag so the
        # next update full-scans again instead of trusting a partial set.
        if _git_available(base_path):
            head = _git_head_sha(base_path)
            if head:
                conn.execute(
                    "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                    ("git_head_commit", head),
                )
                repo_info = _git_repo_info(base_path)
                if repo_info:
                    _, pfx = repo_info
                    self._save_dirty_snapshot(conn, base_path, pfx, preserve_on_unreliable=True)

        conn.commit()
        conn.execute("ANALYZE")
        # v1.48.0: снимок входов для следующего полного скана — после успеха, к только что записанному built_at.
        _publish_snapshot(conn, db_path, digests)
        conn.close()

        elapsed = time.time() - t0
        logger.info("Incremental update done in %.1fs", elapsed)

        return {
            "added": len(added_paths),
            "changed": len(changed_paths),
            "removed": len(removed_paths),
            "git_fast_path": False,
            "git_fallback_reason": fallback_reason or None,
        }

    def _update_git_fast(
        self,
        conn: sqlite3.Connection,
        base_path: str,
        base: Path,
        git_changed: set[str],
        git_head: str,
        prefix: str,
        build_calls: bool,
        has_metadata: bool,
        has_fts: bool,
        has_synonyms: bool,
        reusable_dirty: _GitDirtyResult | None = None,
    ) -> dict:
        """Git-accelerated incremental update — only process changed files."""
        # --- BSL delta ---
        bsl_changed_rel = {p for p in git_changed if p.lower().endswith(".bsl")}

        db_modules: dict[str, dict] = {}
        for row in conn.execute("SELECT id, rel_path, mtime, size FROM modules"):
            db_modules[row["rel_path"]] = {
                "id": row["id"],
                "mtime": row["mtime"],
                "size": row["size"],
            }

        added: set[str] = set()
        changed: set[str] = set()
        removed: set[str] = set()

        for rel in bsl_changed_rel:
            full_path = base / rel
            if full_path.exists():
                if rel in db_modules:
                    changed.add(rel)
                else:
                    added.add(rel)
            else:
                if rel in db_modules:
                    removed.add(rel)

        to_remove = removed | changed
        to_add = added | changed

        logger.info(
            "Git fast path: %d changed files (%d bsl: +%d ~%d -%d)",
            len(git_changed),
            len(bsl_changed_rel),
            len(added),
            len(changed),
            len(removed),
        )

        # Build disk_files map for files to add
        disk_files: dict[str, Path] = {}
        for rel in to_add:
            fp = base / rel
            if fp.exists():
                disk_files[rel] = fp

        bsl_delta = bool(to_remove or to_add)

        if bsl_delta:
            # v1.48.0: крупная дельта — в процессах (общий исполнитель сборки), малая — в координаторе.
            results = _parse_bsl_files(
                [disk_files[rel] for rel in sorted(to_add) if rel in disk_files], base_path, build_calls
            )

            # Casefolded names of common modules touched by this delta (NEW from
            # results, OLD queried before delete) — drives per-delta re-resolve.
            changed_common_cf: set[str] = {
                r.info.object_name.casefold()
                for r in results
                if r.info.category == "CommonModules" and r.info.module_type == "Module" and r.info.object_name
            }
            # v17: пары (категория, casefold(объект)) модулей менеджеров дельты — уровень manager.
            changed_managers: set[tuple[str, str]] = _changed_manager_pairs(results)

            with conn:
                if to_remove:
                    # metadata_code_usages has no module_id index (weight) — batch
                    # delete by chunk to stay under the SQLite variable limit.
                    removed_ids = [db_modules[rel]["id"] for rel in to_remove if rel in db_modules]
                    # Old common-module names for the call-graph re-resolve — only
                    # needed when calls are built; chunk to stay under the SQLite
                    # variable limit (like the metadata_code_usages delete below).
                    if build_calls and removed_ids:
                        _collect_removed_resolution_targets(conn, removed_ids, changed_common_cf, changed_managers)
                    for chunk in _chunked(removed_ids):
                        placeholders = ",".join("?" * len(chunk))
                        try:
                            conn.execute(
                                f"DELETE FROM metadata_code_usages WHERE module_id IN ({placeholders})",
                                chunk,
                            )
                        except sqlite3.OperationalError:
                            pass  # table may not exist in pre-v13 index
                    for rel in to_remove:
                        mod_info = db_modules.get(rel)
                        if mod_info is None:
                            continue
                        mod_id = mod_info["id"]
                        method_ids = [
                            row[0] for row in conn.execute("SELECT id FROM methods WHERE module_id = ?", (mod_id,))
                        ]
                        if method_ids:
                            placeholders = ",".join("?" * len(method_ids))
                            conn.execute(
                                f"DELETE FROM calls WHERE caller_id IN ({placeholders})",
                                method_ids,
                            )
                            if has_fts:
                                conn.execute(
                                    f"DELETE FROM methods_fts WHERE rowid IN ({placeholders})",
                                    method_ids,
                                )
                        conn.execute("DELETE FROM methods WHERE module_id = ?", (mod_id,))
                        try:
                            conn.execute("DELETE FROM regions WHERE module_id = ?", (mod_id,))
                        except sqlite3.OperationalError:
                            pass
                        try:
                            conn.execute("DELETE FROM module_headers WHERE module_id = ?", (mod_id,))
                        except sqlite3.OperationalError:
                            pass
                        conn.execute("DELETE FROM modules WHERE id = ?", (mod_id,))

                self._ensure_callee_key_column(conn)
                self._bulk_insert(conn, results, build_calls)
                # Re-resolve qualified callee_key on unchanged callers of common
                # modules / manager modules touched by this delta (keeps update ≡ build).
                if build_calls:
                    self._reresolve_qualified_callers(conn, changed_common_cf, changed_managers)
                self._refresh_call_resolution_stats(conn)

                if has_fts and results:
                    new_rel_paths = [r.info.relative_path for r in results]
                    placeholders = ",".join("?" * len(new_rel_paths))
                    conn.execute(
                        f"INSERT INTO methods_fts(rowid, name, object_name) "
                        f"SELECT m.id, m.name, mod.object_name "
                        f"FROM methods m JOIN modules mod ON mod.id = m.module_id "
                        f"WHERE mod.rel_path IN ({placeholders})",
                        new_rel_paths,
                    )

                # `or to_remove`: при ЧИСТОМ удалении модуля results пуст, и прежний
                # guard `if results:` оставлял его движения в таблице сиротами навсегда.
                if results or to_remove:
                    # Удаление идёт по ФАЙЛУ, а не по имени документа. Удаление по
                    # document_name сносило строки ОБОИХ модулей документа, а
                    # восстанавливались только строки переобработанного: правка
                    # ObjectModule стирала erp_mechanism/manager_table/adapted/manager_code
                    # из НЕтронутого ManagerModule и наоборот. Дефект пре-существующий
                    # (воспроизводится и на источниках v14), но с появлением manager_code
                    # он стал массовым: у большинства документов с записью из менеджера
                    # есть и ObjectModule. `to_remove` = removed | changed, поэтому
                    # удалённый модуль тоже чистится, а нетронутый сосед остаётся цел.
                    stale_files = set(to_remove) | {r.info.relative_path for r in results}
                    for stale_rel in stale_files:
                        try:
                            conn.execute(
                                "DELETE FROM register_movements WHERE file = ?",
                                (stale_rel,),
                            )
                        except sqlite3.OperationalError:
                            pass
                    # Каталог регистров считаем ОДИН раз перед циклом (см. полную сборку).
                    known_registers = _known_register_names(base)
                    new_movements, _dropped = _movement_rows_for_insert(results, known_registers)
                    if new_movements:
                        conn.executemany(_MOVEMENTS_INSERT_SQL, new_movements)

        # v17: фоновые рёбра модулей, чей ОПИСАТЕЛЬ (форма, объект, предопределённые) изменился
        # при неизменном BSL: владелец находится по пути изменённого описателя (в том числе
        # `.form`, которого нет в наборе метаданных-триггеров). Гейт — build-опция графа.
        if build_calls:
            owners = _launch_descriptor_owners(git_changed)
            if owners[0] or owners[1]:
                with conn:
                    self._ensure_callee_key_column(conn)
                    launch_mods = _launch_context_dependent_modules(conn, owners, set(to_add))
                    if _refresh_launch_rows(conn, base_path, launch_mods):
                        self._refresh_call_resolution_stats(conn)

        # --- Update bsl_count, paths_hash, built_at ---
        stored_count_row = conn.execute("SELECT value FROM index_meta WHERE key = 'bsl_count'").fetchone()
        stored_count = int(stored_count_row["value"]) if stored_count_row else 0
        new_bsl_count = stored_count + len(added) - len(removed)
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("bsl_count", str(new_bsl_count)),
        )

        all_paths = [row[0] for row in conn.execute("SELECT rel_path FROM modules ORDER BY rel_path")]
        new_hash = _paths_hash(all_paths)
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("paths_hash", new_hash),
        )
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("built_at", str(time.time())),
        )

        # --- Level-1: configuration meta (always) ---
        config_meta = _parse_configuration_meta(base_path)
        for key, value in config_meta.items():
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                (key, value),
            )

        # --- Selective metadata refresh based on separate trigger sets ---
        # .xml/.mdo → category-based metadata tables, attrs, synonyms
        xml_mdo_changed = {p for p in git_changed if p.lower().endswith((".xml", ".mdo"))}
        # .form (EDT) ИЛИ */Ext/Form.xml (CF) → form_elements.
        # v1.33.0: без CF-ветки обычная правка формы Конфигуратора не пересобирала
        # form_elements ВООБЩЕ — такой путь попадает только в xml_mdo_changed, а
        # пересборка идёт строго `if form_changed`. Form.xml остаётся и в
        # xml_mdo_changed: он несёт и метаданные объекта.
        # Сузить до `/Forms/<Имя>/Ext/Form.xml` нельзя: у CommonForms промежуточного
        # `Forms/` НЕТ (`CommonForms/<Имя>/Ext/Form.xml`), и такой регекс пропускал бы
        # 433 общие формы на боевом CF — их `main` и `types` замерзали бы навсегда.
        # Признак `*/Ext/Form.xml` точен: на боевом CF 10 124 таких файла, и все до
        # единого — формы (`Ext/Form.xml` вне каталога формы не встречается).
        form_changed = {
            p
            for p in git_changed
            if p.lower().endswith(".form") or re.search(r"(?:^|/)Ext/Form\.xml$", p, re.IGNORECASE)
        }
        # .rights → role_rights only
        rights_changed = {p for p in git_changed if p.lower().endswith(".rights")}
        # .xdto → xdto_packages (via category detection from path)
        xdto_changed = {p for p in git_changed if p.lower().endswith(".xdto")}
        # .command → metadata_references (per-object commands и CommonCommands).
        # Только для metadata refresh; synonym-ветка использует obj_meta_changed
        # без .command, чтобы чистые .command-дельты не триггерили category-wide
        # synonym rescan (perf-регрессия).
        command_changed = {p for p in git_changed if p.lower().endswith(".command")}

        # Categories from .xml/.mdo/.xdto only (NOT .form/.rights/.command) — synonym-ветка.
        obj_meta_changed = xml_mdo_changed | xdto_changed
        # Trigger set для metadata refresh (pointwise + bulk fallback) — включает .command.
        metadata_trigger_set = obj_meta_changed | command_changed
        changed_categories = {p.split("/")[0] for p in metadata_trigger_set} if metadata_trigger_set else set()
        # Категории, разрешённые для synonym-ветки (без .command).
        synonym_changed_categories = {p.split("/")[0] for p in obj_meta_changed} if obj_meta_changed else set()

        # Any meta file changed (union of all trigger sets — включает .command).
        any_meta_changed = xml_mdo_changed | form_changed | rights_changed | xdto_changed | command_changed

        # Telemetry и pointwise_categories инициализируются ДО has_metadata-guard:
        # они используются финальным INFO-логом и фильтром synonym-ветки даже
        # на путях без metadata (BSL-only / .form-only / has_metadata=False).
        pointwise_telemetry = _PointwiseTelemetry()
        pointwise_categories: set[str] = set()

        if metadata_trigger_set and has_metadata:
            # --- Pointwise dispatcher (Round 4: единый has_metadata guard) ---
            opt = _get_optional_tables_state(conn)
            changed_objects, unresolved_categories = _build_changed_objects(metadata_trigger_set, base_path)
            for category in list(changed_categories):
                objects = changed_objects.get(category, set())
                if not _can_use_pointwise(category, objects, unresolved_categories, conn, pointwise_telemetry):
                    continue
                conn.execute("SAVEPOINT pw_cat")
                try:
                    for object_name in objects:
                        if category in _POINTWISE_ELIGIBLE_GROUP_B:
                            _refresh_global_object(conn, base_path, category, object_name, opt)
                        else:
                            _refresh_object(conn, base_path, category, object_name, opt)
                except Exception as exc:  # noqa: BLE001 — любой сбой → fallback
                    conn.execute("ROLLBACK TO pw_cat")
                    conn.execute("RELEASE pw_cat")
                    pointwise_telemetry.note_fallback(category, "refresh_exception", exc)
                    logger.debug("Pointwise refresh failed for %s, falling back: %s", category, exc)
                else:
                    conn.execute("RELEASE pw_cat")
                    pointwise_telemetry.note_pointwise(category, len(objects))
                    pointwise_categories.add(category)

            # --- Bulk fallback (only for categories not handled pointwise) ---
            fallback_categories = changed_categories - pointwise_categories
            if fallback_categories:
                attrs_cats = fallback_categories & (set(_ATTR_CATEGORIES) | set(_PREDEFINED_CATEGORIES))
                ref_cats = fallback_categories & _METADATA_REFERENCES_TRIGGER_CATEGORIES

                md_tables = _collect_metadata_tables(
                    base_path,
                    collect_es="EventSubscriptions" in fallback_categories,
                    collect_sj="ScheduledJobs" in fallback_categories,
                    collect_fo="FunctionalOptions" in fallback_categories,
                    collect_enums="Enums" in fallback_categories,
                    collect_subs="Subsystems" in fallback_categories,
                    collect_http="HTTPServices" in fallback_categories,
                    collect_ws="WebServices" in fallback_categories,
                    collect_xdto="XDTOPackages" in fallback_categories,
                    collect_attrs_categories=attrs_cats,
                    collect_exchange_plans="ExchangePlans" in fallback_categories,
                    collect_defined_types="DefinedTypes" in fallback_categories,
                    collect_pvh_types="ChartsOfCharacteristicTypes" in fallback_categories,
                    collect_metadata_refs_categories=ref_cats,
                    # v16: собираем ровно то, что будет вставлено ниже
                    # (_insert_metadata_tables_selective считает то же условие).
                    collect_common_modules="CommonModules" in fallback_categories,
                    collect_constants="Constants" in fallback_categories,
                    collect_templates=bool(fallback_categories),
                )
                _insert_metadata_tables_selective(conn, md_tables, fallback_categories)
            # v1.50.0 (П11, Д11): метаполя Level-11 — по итоговым таблицам, как у сборки и полного скана (прежде
            # git-путь их не писал, и `index_meta` расходился со свежей сборкой; читатели берут COUNT(*)).
            _recount_object_meta(conn)

        # form_elements: only if .form files changed
        if form_changed and has_metadata:
            # v1.48.0: перечитываются только каталоги форм из Git-дельты; путь вне прежних правил обнаружения и строки
            # форм с написанием пути, которого прежний проход уже не дал бы (каталог переименован только регистром), —
            # прежний полный проход. Изменение формы вне Git-дельты этот путь не видит (объявленная граница Git-пути).
            form_dirs = _form_dirs_from_delta(form_changed, base_path)
            if (
                form_dirs is not None
                and _tables_exist(conn, ("form_elements", "metadata_references"))
                and not _form_rows_spelled_differently(conn, base_path, form_dirs)
            ):
                parsed_forms = _refresh_form_dirs(conn, base_path, form_dirs)
                fe_count = conn.execute("SELECT COUNT(*) FROM form_elements").fetchone()[0]
                logger.info(
                    "git fast path: forms refreshed selectively: %d dirs, %d parsed", len(form_dirs), parsed_forms
                )
            else:
                try:
                    conn.execute("DELETE FROM form_elements")
                except sqlite3.OperationalError:
                    pass
                fe_rows, form_ref_rows = _collect_form_elements(base_path)
                if fe_rows:
                    conn.executemany(_FORM_ELEMENTS_INSERT, fe_rows)
                # v1.47.0: ссылки форм — вместе с form_elements; DELETE описателей их не трогает.
                _replace_form_refs(conn, form_ref_rows)
                fe_count = len(fe_rows)
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("has_form_elements", "1"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("form_elements_count", str(fe_count)),
            )

        # v1.50.0 (П7): запросы макетов СКД — по самой дельте (`.dcs`, `.xml` под `Templates/` и `CommonTemplates/`);
        # путь вне правила обнаружения — домен целиком. Описатель владельца EDT (`.mdo`) домен не трогает.
        template_changed = {p for p in git_changed if _template_query_trigger(p)}
        if template_changed and has_metadata:
            _refresh_template_queries(conn, base_path, template_changed)

        # object_synonyms: selective by category (only .xml/.mdo trigger).
        # Категории, обработанные pointwise (synonyms уже вставлены через
        # _insert_synonym_for_object), исключаются — иначе category-wide DELETE
        # перезаписал бы точечный результат.
        if obj_meta_changed and has_synonyms:
            synonym_cats = (synonym_changed_categories & _SYNONYM_CATEGORIES) - pointwise_categories
            if synonym_cats:
                for cat in synonym_cats:
                    conn.execute("DELETE FROM object_synonyms WHERE category = ?", (cat,))
                synonyms = _collect_object_synonyms(base_path, categories=frozenset(synonym_cats))
                if synonyms:
                    conn.executemany(
                        "INSERT INTO object_synonyms (object_name, category, synonym, file) VALUES (?, ?, ?, ?)",
                        synonyms,
                    )

        # role_rights: only if .rights files or Roles/.xml changed
        # v1.48.0: по самой дельте (_refresh_rights_selective); нестандартная раскладка — прежний полный проход.
        if (rights_changed or (obj_meta_changed and "Roles" in changed_categories)) and not (
            _refresh_rights_selective(conn, base_path, git_changed)
        ):
            try:
                conn.execute("DELETE FROM role_rights")
            except sqlite3.OperationalError:
                pass
            _role_data = _collect_role_data(base_path)
            role_rights = _role_data.rights
            _insert_role_flags(conn, _role_data)
            if role_rights:
                conn.executemany(
                    "INSERT INTO role_rights (role_name, object_name, right_name, file) VALUES (?, ?, ?, ?)",
                    role_rights,
                )
            # v1.9.0: refresh role_rights subset of metadata_references
            try:
                conn.execute("DELETE FROM metadata_references WHERE source_category = 'Roles'")
            except sqlite3.OperationalError:
                pass
            if role_rights:
                rr_refs = _role_rights_to_references(role_rights)
                if rr_refs:
                    try:
                        conn.executemany(
                            "INSERT INTO metadata_references "
                            "(source_object, source_category, ref_object, ref_kind, used_in, path, line) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            rr_refs,
                        )
                    except sqlite3.OperationalError:
                        pass

        # file_paths: incremental for BSL-only, full if any meta file changed
        if any_meta_changed:
            # v1.48.0: прежний полный обход (видит и файлы вне Git-дельты), запись — разностью со строками таблицы.
            file_paths_rows = _collect_file_paths(base_path)
            _apply_file_paths(conn, file_paths_rows)
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("file_paths_count", str(len(file_paths_rows))),
            )
        elif bsl_delta:
            self._refresh_file_paths_delta(conn, base, bsl_changed_rel, added, removed)

        # detected_prefixes
        detected_prefixes = _detect_prefixes(conn)
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("detected_prefixes", json.dumps(detected_prefixes, ensure_ascii=False)),
        )

        # extension_overrides: rebuild if BSL or any meta changed
        if bsl_delta or any_meta_changed:
            try:
                conn.execute("DELETE FROM extension_overrides")
            except sqlite3.OperationalError:
                pass
            override_rows = _collect_extension_overrides(base_path, conn)
            if override_rows:
                conn.executemany(
                    _EXTENSION_OVERRIDES_INSERT,
                    override_rows,
                )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("has_extension_overrides", "1" if override_rows else "0"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
                ("extension_overrides_count", str(len(override_rows))),
            )

        # Save git_head_commit + dirty snapshot. On an unreliable snapshot keep
        # the previous good one and raise git_dirty_unreliable so the next update
        # full-scans; on a reliable snapshot the flag is cleared.
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("git_head_commit", git_head),
        )
        self._save_dirty_snapshot(conn, base_path, prefix, preserve_on_unreliable=True, current=reusable_dirty)

        # Telemetry — одна INFO-строка с агрегатами pointwise/fallback.
        logger.info(
            "git fast path: pointwise refresh used for %d categories (%d objects), "
            "fallback used for %d categories (reasons: %s), bsl modules incremental: %d",
            pointwise_telemetry.pointwise_categories,
            pointwise_telemetry.pointwise_objects,
            pointwise_telemetry.fallback_categories,
            dict(pointwise_telemetry.reasons),
            len(added) + len(changed),
        )

        return {
            "added": len(added),
            "changed": len(changed),
            "removed": len(removed),
        }

    @staticmethod
    def _refresh_file_paths_delta(
        conn: sqlite3.Connection,
        base: Path,
        bsl_changed_rel: set[str],
        added: set[str],
        removed: set[str],
    ) -> None:
        """Incremental update of file_paths for changed BSL files only."""
        all_affected = added | removed | bsl_changed_rel
        for rel in all_affected:
            try:
                conn.execute("DELETE FROM file_paths WHERE rel_path = ?", (rel,))
            except sqlite3.OperationalError:
                pass

        new_rows: list[tuple] = []
        for rel in all_affected:
            fp = base / rel
            if fp.exists():
                try:
                    st = fp.stat()
                except OSError:
                    continue
                ext = fp.suffix.lower()
                parts = rel.split("/")
                dir_path = "/".join(parts[:-1]) if len(parts) > 1 else ""
                filename = fp.name
                depth = len(parts)
                new_rows.append((rel, ext, dir_path, filename, depth, st.st_size, st.st_mtime))

        if new_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO file_paths "
                "(rel_path, extension, dir_path, filename, depth, size, mtime) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                new_rows,
            )

        count = conn.execute("SELECT COUNT(*) FROM file_paths").fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("file_paths_count", str(count)),
        )

    # --- Private helpers ---

    @staticmethod
    def _ensure_callee_key_column(conn: sqlite3.Connection) -> None:
        """Defensively add ``calls.callee_key`` if a same-version DB lacks it.

        A v14 index is always created via a full rebuild (old_version < 14 forces
        it), so the column exists on every real v14 DB. This guard mirrors the
        defensive ``CREATE TABLE IF NOT EXISTS`` pattern used elsewhere and keeps
        the incremental INSERT from failing should a malformed DB slip through.

        v17: та же защита для ``callee_via`` / ``call_kind`` и частичного индекса
        ``idx_calls_by_name`` — одноимённая, но неполная база не должна ронять
        инкрементальный INSERT шестью колонками; и для ``modules.launch_marker``.
        """
        try:
            cols = conn.execute("PRAGMA table_info(calls)").fetchall()
            names = {(c[1] if not isinstance(c, sqlite3.Row) else c["name"]) for c in cols}
            if "callee_key" not in names:
                conn.execute("ALTER TABLE calls ADD COLUMN callee_key TEXT")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_calls_callee_key ON calls(callee_key)")
            if "callee_via" not in names:
                conn.execute("ALTER TABLE calls ADD COLUMN callee_via TEXT")
            if "call_kind" not in names:
                conn.execute("ALTER TABLE calls ADD COLUMN call_kind TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_calls_by_name ON calls(call_kind) "
                "WHERE call_kind IN ('background', 'background_dynamic')"
            )
            mod_cols = conn.execute("PRAGMA table_info(modules)").fetchall()
            mod_names = {(c[1] if not isinstance(c, sqlite3.Row) else c["name"]) for c in mod_cols}
            if mod_cols and "launch_marker" not in mod_names:
                conn.execute("ALTER TABLE modules ADD COLUMN launch_marker INTEGER")
        except sqlite3.OperationalError:
            pass

    @staticmethod
    def _ensure_callee_short_index(conn: sqlite3.Connection) -> None:
        """Self-heal: create ``idx_calls_callee_short`` if a v14 DB lacks it.

        Build paths get the index from ``_SCHEMA_SQL`` (both executescript sites).
        This guard exists ONLY for already-built v14 DBs created before the index
        existed: ``_update_locked`` calls it UNCONDITIONALLY on every update (incl.
        no-op / metadata-only), since ``_SCHEMA_SQL`` is not re-run on the update
        path. DDL comes from the single-source ``_callee_short_expr`` — same
        expression as the schema and the query (no drift). ``IF NOT EXISTS`` makes
        it a cheap no-op once present.
        """
        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_calls_callee_short "
                f"ON calls({_callee_short_expr('callee_name')} COLLATE NOCASE)"
            )
        except sqlite3.OperationalError:
            pass

    @staticmethod
    def _ensure_meth_module_index(conn: sqlite3.Connection) -> None:
        """Self-heal: create ``idx_meth_module`` if a v14 DB lacks it.

        FK index on ``methods(module_id)`` that lets ``_resolve_target_key`` go
        modules→methods by an index lookup instead of scanning all methods (the
        ``py_lower(name)`` predicate already defeats ``idx_meth_name``). Build
        paths get it from ``_SCHEMA_SQL``; this guard covers already-built v14 DBs
        created before the index existed (``_SCHEMA_SQL`` is not re-run on update).
        Called UNCONDITIONALLY by ``_update_locked`` on every update. ``IF NOT
        EXISTS`` makes it a cheap no-op once present.
        """
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_meth_module ON methods(module_id)")
        except sqlite3.OperationalError:
            pass

    @staticmethod
    def _refresh_call_resolution_stats(conn: sqlite3.Connection) -> None:
        """Recompute call-resolution aggregates over the WHOLE calls table.

        Writes ``calls_total`` / ``calls_resolved`` into ``index_meta`` with a
        single SQL pass. Must be called AFTER ``_bulk_insert`` in every write
        path (full build, full-scan update, git fast path) — counting inside
        ``_bulk_insert`` would only see the current batch on an incremental run.
        """
        try:
            row = conn.execute("SELECT COUNT(*), COUNT(callee_key) FROM calls").fetchone()
        except sqlite3.OperationalError:
            return
        total = row[0] if row else 0
        resolved = row[1] if row else 0
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("calls_total", str(total)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            ("calls_resolved", str(resolved)),
        )

    @staticmethod
    def _reresolve_qualified_callers(
        conn: sqlite3.Connection,
        changed_common_cf: set[str] | None,
        changed_managers: set[tuple[str, str]] | None = None,
    ) -> int:
        """Re-resolve ``callee_key`` of qualified ``A.B`` edges against current DB.

        The incremental update only re-resolves edges of REPROCESSED modules, so a
        qualified edge from an UNCHANGED caller keeps a stale key when its target
        common module ``A`` changed (rename / delete / export-flip / add). This pass
        recomputes such keys with the SAME resolver as build (``_build_common_exported``
        + ``_make_callee_key`` + ``casefold``) so ``update`` matches a fresh build.

        ``changed_common_cf`` — casefolded names of common modules touched by the
        delta; only edges ``A.B`` with ``A`` in this set are recomputed. ``None`` =
        GLOBAL mode (every qualified edge), for the one-time legacy migration. An
        empty set is a no-op for this tier. Returns the number of updated edges.

        v17 — второй уровень, ``manager``: строки ``callee_via IS NOT NULL``, чья пара
        ``(callee_via, casefold(X))`` входит в ``changed_managers`` (модуль менеджера появился,
        исчез, перечитан; ``None`` — все). Уровень общих модулей пересчитывает только строки
        ``callee_via IS NULL AND (call_kind IS NULL OR call_kind='background')``: иначе он
        обнулил бы ключи менеджеров и «разрешил» бы члены цепочки.

        A correctness-first single scan (not ``LIKE 'A.%'``): the resolver matches
        module names via ``casefold()``, but LIKE/NOCASE does not fold Cyrillic, so an
        indexed prefix would miss differently-cased callers and break ``update ≡ build``.
        """
        common_off = changed_common_cf is not None and not changed_common_cf
        mgr_off = changed_managers is not None and not changed_managers
        if common_off and mgr_off:
            return 0
        updates: list[tuple[str | None, int]] = []
        if not common_off:
            common = _build_common_exported(conn)
            # Positional access (row[i]) — works for both sqlite3.Row and tuple
            # factories, and ``rowid`` is not always addressable by name.
            for row in conn.execute(
                "SELECT rowid, callee_name, callee_key FROM calls WHERE instr(callee_name,'.')>0 "
                "AND callee_via IS NULL AND (call_kind IS NULL OR call_kind='background')"
            ):
                rowid, callee_name, stored = row[0], row[1], row[2]
                a, _, b = callee_name.partition(".")
                if changed_common_cf is not None and a.casefold() not in changed_common_cf:
                    continue
                rel = common.get((a.casefold(), b.casefold()))
                new_key = _make_callee_key(rel, b) if rel else None
                if new_key != stored:
                    updates.append((new_key, rowid))
        if not mgr_off:
            managers = _build_manager_modules(conn)
            for row in conn.execute(
                "SELECT rowid, callee_name, callee_key, callee_via FROM calls WHERE callee_via IS NOT NULL"
            ):
                rowid, name, stored, via = row[0], row[1], row[2], row[3]
                if changed_managers is not None and (via, name.partition(".")[0].casefold()) not in changed_managers:
                    continue
                new_key = _manager_callee_key(managers, via, name)
                if new_key != stored:
                    updates.append((new_key, rowid))
        if updates:
            conn.executemany("UPDATE calls SET callee_key=? WHERE rowid=?", updates)
        return len(updates)

    @staticmethod
    def _reresolve_qualified_callers_once(conn: sqlite3.Connection) -> int:
        """One-time GLOBAL re-resolve of qualified ``callee_key`` for legacy v14 DBs.

        Idempotent via the ``qualified_callers_reresolved`` meta flag — heals drift
        accumulated by updates made BEFORE the per-delta re-resolve existed. New builds
        set the flag in ``_write_meta`` (already consistent), so this fires only once,
        on the next update of a pre-existing index. No schema change / BUILDER_VERSION
        bump. ``_ensure_callee_key_column`` first keeps it self-sufficient for a
        malformed v14 DB lacking the column. Returns rows updated (0 if already done).
        """
        IndexBuilder._ensure_callee_key_column(conn)
        if IndexBuilder._meta_get(conn, "qualified_callers_reresolved"):
            return 0
        with conn:
            n = IndexBuilder._reresolve_qualified_callers(conn, None)
            IndexBuilder._refresh_call_resolution_stats(conn)
            IndexBuilder._meta_set(conn, "qualified_callers_reresolved", "1")
        return n

    @staticmethod
    def _meta_get(conn: sqlite3.Connection, key: str) -> str | None:
        """Read a single ``index_meta`` value (k/v store; None if missing)."""
        row = conn.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        return row[0] if isinstance(row, tuple) else row["value"]

    @staticmethod
    def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
        """Upsert a single ``index_meta`` value."""
        conn.execute(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            (key, str(value)),
        )

    @staticmethod
    def _register_casefold_udf(conn: sqlite3.Connection) -> None:
        """Register a NULL-safe ``py_casefold`` UDF on this connection.

        The update connection (``_update_locked``) registers NO UDF — unlike
        ``IndexReader`` which sets ``py_lower`` (``.lower()``). The builtin SQLite
        ``lower()`` does NOT fold Cyrillic, so the in-place purge needs its own
        Python folder. ``casefold()`` is used for consistency with
        ``_BSL_GLOBAL_FUNCS_LOWER`` and the extraction-time check.
        """
        conn.create_function("py_casefold", 1, lambda s: s.casefold() if s is not None else None)

    @staticmethod
    def _purge_call_noise_once(conn: sqlite3.Connection) -> int:
        """One-time in-place purge of bare-global noise from a legacy ``calls`` table.

        Idempotent via the ``calls_noise_cleaned`` meta flag: new builds set the
        flag in ``_write_meta`` (extraction filter already produced clean data),
        so this only fires on indexes built before the filter existed. Deletes
        ONLY unresolved (``callee_key IS NULL``) bare (``instr(name,'.')=0``) rows
        whose name is a reserved platform global — physically cannot touch a real
        edge. Recomputes ``calls_total`` / ``calls_resolved`` so the meta invariant
        holds even when the surrounding update has no BSL delta (no-op / git-fast).

        Returns the number of deleted rows (0 if already cleaned).
        """
        if IndexBuilder._meta_get(conn, "calls_noise_cleaned"):
            return 0
        IndexBuilder._register_casefold_udf(conn)
        names = list(_BSL_GLOBAL_FUNCS_LOWER)
        placeholders = ",".join("?" * len(names))
        with conn:
            cur = conn.execute(
                "DELETE FROM calls "
                "WHERE callee_key IS NULL AND instr(callee_name, '.') = 0 "
                f"AND py_casefold(callee_name) IN ({placeholders})",
                names,
            )
            deleted = cur.rowcount
            IndexBuilder._refresh_call_resolution_stats(conn)
            IndexBuilder._meta_set(conn, "calls_noise_cleaned", "1")
        return deleted

    @staticmethod
    def _module_ids(conn: sqlite3.Connection, results: list[FileResult]) -> dict[str, int]:
        """``rel_path -> modules.id`` для модулей порции: на малой порции — выборка по её путям, на крупной —
        прежний проход по всей таблице (лимит переменных SQLite)."""
        path_to_id: dict[str, int] = {}
        if 0 < len(results) <= 900:
            paths = [r.info.relative_path for r in results]
            ph = ",".join("?" * len(paths))
            cur = conn.execute(f"SELECT id, rel_path FROM modules WHERE rel_path IN ({ph})", paths)  # noqa: S608
        else:
            cur = conn.execute("SELECT id, rel_path FROM modules")
        # rel_path -> module_id (sqlite3 without row_factory returns tuples (id, rel_path))
        for row in cur:
            if isinstance(row, sqlite3.Row):
                path_to_id[row["rel_path"]] = row["id"]
            else:
                path_to_id[row[1]] = row[0]
        return path_to_id

    @staticmethod
    def _bulk_insert(
        conn: sqlite3.Connection,
        results: list[FileResult],
        build_calls: bool,
    ) -> None:
        """Insert modules, methods, and calls in batch (результаты в памяти — одной порцией)."""
        IndexBuilder._bulk_insert_batches(conn, (results,), build_calls)

    @staticmethod
    def _bulk_insert_batches(
        conn: sqlite3.Connection,
        batches: Iterable[list[FileResult]],
        build_calls: bool,
    ) -> _BulkInsertStats:
        """Insert modules, methods, and calls — две фазы по порциям (v1.48.0).

        Фаза 1 — modules и methods ВСЕХ порций (и привязанные к модулю regions, module_headers, code usages);
        фаза 2 — calls: локальный и общий адресат, модуль менеджера резолвятся по окончательному набору модулей и
        методов, поэтому вызов в общий модуль из последней порции получает тот же ``callee_key``, что при одной
        порции. ``batches`` читается дважды: список порций или ``ResultSpool`` (полная сборка не держит в памяти
        все ``FileResult``)."""
        stats = _BulkInsertStats()
        # Копия миллионов вызовов не нужна: строки calls собираются из r.raw_calls во второй фазе.
        has_calls = False
        for results in batches:
            module_rows: list[tuple] = []
            for r in results:
                module_rows.append(
                    (
                        r.info.relative_path,
                        r.info.category,
                        r.info.object_name,
                        r.info.module_type,
                        r.info.form_name,
                        1 if r.info.is_form_module else 0,
                        r.mtime,
                        r.size,
                        None if r.launch_marker is None else int(r.launch_marker),
                    )
                )

            conn.executemany(
                "INSERT OR REPLACE INTO modules "
                "(rel_path, category, object_name, module_type, form_name, is_form, mtime, size, launch_marker) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                module_rows,
            )
            path_to_id = IndexBuilder._module_ids(conn, results)

            # Insert methods; calls map method_idx -> method_id in phase 2
            method_rows: list[tuple] = []
            region_rows: list[tuple] = []
            header_rows: list[tuple] = []
            usage_rows: list[tuple] = []
            for r in results:
                stats.modules += 1
                stats.methods += len(r.methods)
                stats.calls += len(r.raw_calls)
                if r.movements:
                    stats.movement_results.append(r._replace(methods=[], raw_calls=[], regions=[], code_usages=()))
                mod_id = path_to_id.get(r.info.relative_path)
                if mod_id is None:
                    continue
                for method in r.methods:
                    method_rows.append(
                        (
                            mod_id,
                            method["name"],
                            method["type"],
                            1 if method["is_export"] else 0,
                            method["params"],
                            method["line"],
                            method["end_line"],
                            method.get("loc"),
                        )
                    )
                if build_calls and r.raw_calls:
                    has_calls = True
                for reg in r.regions:
                    region_rows.append((mod_id, reg["name"], reg["line"], reg["end_line"]))
                if r.header_comment is not None:
                    header_rows.append((mod_id, r.header_comment))
                # Reverse code-usages (v1.14.0). object_ref_key = object_ref.lower()
                # computed here for indexed, Cyrillic-aware case-insensitive lookup.
                for object_ref, member_path, usage_kind, line in r.code_usages:
                    usage_rows.append((mod_id, object_ref, object_ref.lower(), member_path, usage_kind, line))

            conn.executemany(
                "INSERT OR REPLACE INTO methods "
                "(module_id, name, type, is_export, params, line, end_line, loc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                method_rows,
            )
            if region_rows:
                conn.executemany(
                    "INSERT INTO regions (module_id, name, line, end_line) VALUES (?, ?, ?, ?)",
                    region_rows,
                )
            if header_rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO module_headers (module_id, header_comment) VALUES (?, ?)",
                    header_rows,
                )
            if usage_rows:
                conn.executemany(
                    "INSERT INTO metadata_code_usages "
                    "(module_id, object_ref, object_ref_key, member_path, usage_kind, line) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    usage_rows,
                )

        # Insert calls — need to resolve method_idx to method_id
        if not has_calls:
            return stats
        common_exported = _build_common_exported(conn)
        # Модули менеджеров — после вставки modules: модули всех порций уже в таблице.
        managers = _build_manager_modules(conn)
        for results in batches:
            IndexBuilder._insert_calls_batch(conn, results, common_exported, managers)
        return stats

    @staticmethod
    def _insert_calls_batch(
        conn: sqlite3.Connection,
        results: list[FileResult],
        common_exported: dict[tuple[str, str], str | None],
        managers: dict[tuple[str, str], str | None],
    ) -> None:
        """Строки calls порции — по окончательным modules/methods (фаза 2 ``_bulk_insert_batches``)."""
        path_to_id = IndexBuilder._module_ids(conn, results)
        # Module ids of the CURRENT batch (the only callers we resolve here).
        # NOTE: path_to_id may span the WHOLE DB, so take ids from ``results``.
        batch_ids = [path_to_id[r.info.relative_path] for r in results if r.info.relative_path in path_to_id]
        # On a small increment, narrow the two batch-local lookups to the batch
        # (indexed IN scan) instead of scanning every method in the DB. The
        # threshold keeps the IN list under SQLITE_MAX_VARIABLE_NUMBER and lets
        # large batches / full builds keep the plain full scan. ``common_exported``
        # always needs whole-DB visibility (handled by _build_common_exported).
        narrow = 0 < len(batch_ids) <= 900

        # Build module_id -> method IDs ORDERED BY line (method_idx in raw_calls
        # indexes this list; the ORDER BY MUST be preserved or caller_id drifts).
        methods_by_module: dict[int, list[int]] = {}
        if narrow:
            ph = ",".join("?" * len(batch_ids))
            mbm_cur = conn.execute(
                f"SELECT id, module_id FROM methods WHERE module_id IN ({ph}) "  # noqa: S608
                "ORDER BY module_id, line",
                batch_ids,
            )
        else:
            mbm_cur = conn.execute("SELECT id, module_id FROM methods ORDER BY module_id, line")
        for row in mbm_cur:
            if isinstance(row, sqlite3.Row):
                mid, modid = row["id"], row["module_id"]
            else:
                mid, modid = row[0], row[1]
            methods_by_module.setdefault(modid, []).append(mid)

        # Resolution lookups. Provably-safe tiers only:
        #   local           — bare ``B()`` → a method of the caller's own module
        #                      (caller ∈ batch, so batch-local lookup suffices)
        #   common_exported — ``A.B()`` → an exported method of common module A
        #                      (target may be in an UNCHANGED module → whole-DB)
        #   manager (v17)   — ``Коллекция.X.Метод()`` (via задан) → модуль менеджера X:
        #                      реальный путь либо синтетический ``/<Кат>/<X>/ManagerModule.bsl``
        #                      (модуля нет или их несколько) — см. _manager_callee_key.
        # Variable/value calls (``Объект.Метод``) are intentionally NOT resolved;
        # ``member`` (``Выражение.Член.Метод``) is never resolved.
        # Value ``None`` marks an ambiguous key (multiple candidates) → NULL.
        local_lookup: dict[tuple[int, str], str | None] = {}
        if narrow:
            ph = ",".join("?" * len(batch_ids))
            ll_cur = conn.execute(
                "SELECT mod.id AS module_id, mod.rel_path AS rel_path, me.name AS name "
                "FROM methods me JOIN modules mod ON me.module_id = mod.id "
                f"WHERE mod.id IN ({ph})",  # noqa: S608
                batch_ids,
            )
        else:
            ll_cur = conn.execute(
                "SELECT mod.id AS module_id, mod.rel_path AS rel_path, me.name AS name "
                "FROM methods me JOIN modules mod ON me.module_id = mod.id"
            )
        for row in ll_cur:
            if isinstance(row, sqlite3.Row):
                module_id, rel_path, mname = row["module_id"], row["rel_path"], row["name"]
            else:
                module_id, rel_path, mname = row
            lk = (module_id, mname.casefold())
            local_lookup[lk] = None if lk in local_lookup else rel_path

        def _resolve_callee_key(caller_module_id: int, callee: str, via: str | None, kind: str | None) -> str | None:
            if kind in ("member", "background_dynamic"):
                return None
            if via:
                # Коллекция.X.Метод — уровень manager ПЕРВЫМ.
                return _manager_callee_key(managers, via, callee)
            if "." in callee:
                # Qualified A.B — only common-exported is safe to resolve.
                a, _, b = callee.partition(".")
                rel = common_exported.get((a.casefold(), b.casefold()))
                return _make_callee_key(rel, b) if rel else None
            # Bare B — resolve only within the caller's own module.
            rel = local_lookup.get((caller_module_id, callee.casefold()))
            return _make_callee_key(rel, callee) if rel else None

        def _call_rows():
            # Генератор, а не список: миллионы строк не держатся в памяти второй раз.
            for r in results:
                mod_id = path_to_id.get(r.info.relative_path)
                if mod_id is None:
                    continue
                method_ids = methods_by_module.get(mod_id, [])

                for method_idx, callee_name, call_line, via, kind in r.raw_calls:
                    if method_idx < len(method_ids):
                        caller_method_id = method_ids[method_idx]
                        callee_key = _resolve_callee_key(mod_id, callee_name, via, kind)
                        yield (caller_method_id, callee_name, call_line, callee_key, via, kind)

        conn.executemany(
            "INSERT INTO calls (caller_id, callee_name, line, callee_key, callee_via, call_kind) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            _call_rows(),
        )

    @staticmethod
    def _write_meta(
        conn: sqlite3.Connection,
        base_path: str,
        bsl_count: int,
        paths_hash: str,
        build_calls: bool,
        build_metadata: bool = False,
        config_meta: dict[str, str] | None = None,
        build_fts: bool = False,
        detected_prefixes: list[str] | None = None,
        file_paths_count: int = 0,
        build_synonyms: bool = False,
    ) -> None:
        """Write index metadata."""
        meta_entries = [
            ("version", str(BUILDER_VERSION)),
            ("bsl_count", str(bsl_count)),
            ("paths_hash", paths_hash),
            ("built_at", str(time.time())),
            ("builder_version", str(BUILDER_VERSION)),
            ("base_path", base_path),
            ("has_calls", "1" if build_calls else "0"),
            ("has_metadata", "1" if build_metadata else "0"),
            ("has_fts", "1" if build_fts else "0"),
            ("has_synonyms", "1" if build_synonyms else "0"),
            ("file_paths_count", str(file_paths_count)),
            # A full build produces clean data (extraction filter applied), so the
            # legacy in-place purge in update() can skip straight away.
            ("calls_noise_cleaned", "1"),
            # A full build resolves every qualified callee_key in one pass against
            # the final DB state, so the one-time global re-resolve migration in
            # update() can skip straight away (no accumulated drift to heal).
            ("qualified_callers_reresolved", "1"),
        ]
        # Level-1: Configuration metadata
        if config_meta:
            for key, value in config_meta.items():
                meta_entries.append((key, value))

        # Detected custom prefixes
        if detected_prefixes:
            meta_entries.append(
                (
                    "detected_prefixes",
                    json.dumps(
                        detected_prefixes,
                        ensure_ascii=False,
                    ),
                )
            )

        conn.executemany(
            "INSERT OR REPLACE INTO index_meta (key, value) VALUES (?, ?)",
            meta_entries,
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Glob pattern dispatcher (whitelist-based, not universal translator)
# ---------------------------------------------------------------------------
def _can_index_glob(pattern: str) -> tuple[str, dict] | None:
    """Check if a glob pattern can be served from the file_paths index.

    Returns (strategy_name, params) or None for FS fallback.

    Supported patterns:
      **/*.ext            → ('by_extension', {ext: '.ext'})
      **/Dir/**/*.ext     → ('under_prefix_ext', {dir_name: 'Dir', ext: '.ext'})
      Dir/**/*.ext        → ('prefix_recursive_ext', {prefix: 'Dir', ext: '.ext'})
      Dir/*/File.ext      → ('dir_file', {dir: 'Dir', file: 'File.ext'})
      Dir/** or Dir/**/*  → ('under_prefix', {prefix: 'Dir'})
      exact/path          → ('exact', {path: 'exact/path'})
      **/Name.*           → ('name_wildcard', {name_prefix: 'Name', ext: ''})
      **/Name.ext         → ('name_exact', {filename: 'Name.ext'})

    v1.40.0: источник истины — ``pathlib.Path.glob()`` той же маски (сессия без
    индекса) по СТРУКТУРЕ: глубина, граница компонента, точка расширения. Прежде
    ``**/Name.ext`` было префиксом имени (``Номенклатура.xml`` отдавало и
    ``НоменклатураКонтрагентов.xml``), ``**/Dir/**`` не видело ``Dir`` верхнего
    уровня и файлы прямо в ``Dir``, а ``Dir/*/File.ext`` — любую глубину. Регистр букв
    в этот релиз не входит: индексная ветка отвечает по правилам SQLite, как и прежде.
    """
    if not pattern:
        return None

    # Normalize to POSIX
    pattern = pattern.replace("\\", "/")

    # **/*.ext — all files with given extension
    if pattern.startswith("**/") and pattern.count("/") == 1:
        rest = pattern[3:]  # after **/
        if "*" not in rest and "?" not in rest:
            # **/Name.ext — specific file by name
            if "." in rest:
                return ("name_exact", {"filename": rest})
            return None
        if rest.startswith("*.") and "*" not in rest[2:] and "?" not in rest[2:]:
            ext = "." + rest[2:]
            return ("by_extension", {"ext": ext})
        if rest == "*":
            # **/* — all files (too broad, let FS handle)
            return None
        # **/Name.* — name wildcard
        if rest.endswith(".*") and "*" not in rest[:-2] and "?" not in rest[:-2]:
            name_prefix = rest[:-2]
            return ("name_wildcard", {"name_prefix": name_prefix, "ext": ""})
        return None

    # Dir/**/*.ext — recursive under prefix (anchored), filter by extension
    m = re.match(r"^([^*?]+)/\*\*/\*(\.[^/*?]+)$", pattern)
    if m:
        return ("prefix_recursive_ext", {"prefix": m.group(1), "ext": m.group(2)})

    # **/Dir/**/*.ext — recursive under directory name, filter by extension
    m = re.match(r"^\*\*/([^/*?]+)/\*\*/\*(\.[^/*?]+)$", pattern)
    if m:
        return ("under_prefix_ext", {"dir_name": m.group(1), "ext": m.group(2)})

    # Dir/** or Dir/**/*
    if pattern.endswith("/**") or pattern.endswith("/**/*"):
        prefix = pattern.split("/**")[0]
        if "*" not in prefix and "?" not in prefix:
            return ("under_prefix", {"prefix": prefix})
        return None

    # Dir/*/File.ext — single-level wildcard
    parts = pattern.split("/")
    if len(parts) == 3 and parts[1] == "*" and "*" not in parts[0] and "*" not in parts[2]:
        return ("dir_file", {"dir": parts[0], "file": parts[2]})

    # No wildcards — exact path
    if "*" not in pattern and "?" not in pattern:
        return ("exact", {"path": pattern})

    # Everything else → fallback to FS
    return None


def _glob_explicit_extension(kind: str, params: dict) -> str | None:
    """Явный суффикс маски (``.rights``) либо ``None``, если маска расширения не называет.

    v1.43.0: навигационный индекс хранит только ``_FILE_NAV_EXTENSIONS``; маска с ДРУГИМ явным
    расширением отвечала бы из него ложным нулём, поэтому ридер отдаёт для неё ``None``.
    """
    if kind in ("by_extension", "prefix_recursive_ext", "under_prefix_ext"):
        return params["ext"]
    if kind in ("dir_file", "name_exact", "exact"):
        name = str(params.get("file") or params.get("filename") or params.get("path") or "").rsplit("/", 1)[-1]
        dot = name.rfind(".")
        return name[dot:] if dot > 0 else None
    return None


# ---------------------------------------------------------------------------
# Defensive reader (v1.26.0, Finding #1): transient-safe wrapper + zero-stats
# ---------------------------------------------------------------------------
# Stable ASCII engine texts (locale-independent) of the ONLY two transient
# OperationalError classes an in-place rebuild can produce on a concurrent old reader.
_TRANSIENT_SQLITE_MARKERS = ("no such table", "database is locked")


def _transient_safe(sentinel_factory):
    """Decorate an IndexReader READ-method reachable via ``idx_reader.<m>()``.

    An in-place rebuild can make a concurrent OLD reader hit a TRANSIENT
    ``OperationalError`` — the DROP→CREATE window (``"no such table"``) or the brief
    exclusive lock of best-effort ``VACUUM`` (``"database is locked"``). Those degrade
    to a FRESH per-call sentinel instead of crashing. **Any other** ``OperationalError``
    (``"no such column"``, a SQL typo, ``"disk I/O error"``, ``"malformed"``, …) is
    **RE-RAISED** — swallowing a real defect into an empty result would slip past the
    tests (that is the very 'new bug' to avoid). ``sentinel_factory()`` is called fresh
    per invocation (mutable sentinels must NOT be shared singletons).

    Honest caveat (also in scope): ``"database is locked"`` could in theory surface
    OUTSIDE a rebuild under rare lock contention (unlikely with WAL + RO readers + a
    single ``_BuildLock``-serialized writer) — there it too degrades to the sentinel.
    Acceptable best-effort for a transient error. In normal operation (no rebuild) this
    decorator is a no-op (nothing to catch)."""

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if not any(m in str(exc).lower() for m in _TRANSIENT_SQLITE_MARKERS):
                    raise
                logger.debug("_transient_safe: %s degraded to sentinel (%s)", fn.__name__, exc)
                return sentinel_factory()

        wrapper._is_transient_safe = True  # marker for the AST coverage gate
        return wrapper

    return decorator


def _zero_stats() -> dict:
    """Fresh zero-filled mirror of ``IndexReader.get_statistics()`` — the per-call
    sentinel for the ``@_transient_safe``-wrapped ``get_statistics`` (a concurrent reader
    during an in-place rebuild gets a stable-shaped payload, never an ``OperationalError``).

    MUST carry the SAME key set as ``get_statistics`` (consumers do ``**stats`` and
    ``.get(...)``); ``test_zero_stats_key_parity`` fails on any drift. Returned fresh
    (factory) — never a shared singleton (a consumer mutating it would poison the next
    call)."""
    return {
        "modules": 0,
        "methods": 0,
        "calls": 0,
        "exports": 0,
        "built_at": None,
        "config_name": None,
        "config_version": None,
        "config_synonym": None,
        "config_vendor": None,
        "source_format": None,
        "config_role": None,
        "has_metadata": False,
        "has_fts": False,
        "bsl_count": None,
        "builder_version": None,
        "event_subscriptions": 0,
        "scheduled_jobs": 0,
        "functional_options": 0,
        "role_rights": 0,
        "register_movements": 0,
        "enum_values": 0,
        "subsystem_content": 0,
        "http_services": 0,
        "web_services": 0,
        "xdto_packages": 0,
        "file_paths": 0,
        "object_synonyms": 0,
        "regions": 0,
        "module_headers": 0,
        "extension_overrides": 0,
        "form_elements": 0,
        "object_attributes": 0,
        "predefined_items": 0,
        "metadata_references": 0,
        "exchange_plan_content": 0,
        "defined_types": 0,
        "characteristic_types": 0,
        "metadata_code_usages": 0,
        # v16: объявленный состав конфигурации
        "declared_register_records": 0,
        "role_flags": 0,
        "role_exclusions": 0,
        "common_module_props": 0,
        "constants": 0,
        "templates": 0,
        "git_head_commit": None,
        "git_accelerated": False,
    }


def stats_indicate_load_failure(stats: dict) -> bool:
    """True ⇔ a ``get_statistics()`` result is a zero/load-failure sentinel rather than a
    real index read.

    A VALID index — even an empty one (0 .bsl) — ALWAYS has ``builder_version`` AND
    ``built_at`` written by ``_write_meta``. ``_zero_stats()`` (the ``_transient_safe``
    sentinel) and a mid-rebuild read (where ``_begin_inplace_rebuild`` has stripped those
    keys) both leave BOTH of them ``None``. This is **timing-independent** — it inspects
    the stats actually returned, not the ``build_in_progress`` marker (which a finishing
    rebuild may have already cleared between ``get_statistics`` and a marker re-check).
    Lets consumers refuse to report a partial/transient read as a loaded ``"ok"`` index
    with zero counts (codex High)."""
    return stats.get("builder_version") is None and stats.get("built_at") is None


# ---------------------------------------------------------------------------
# IndexReader (read-only)
# ---------------------------------------------------------------------------
class IndexReader:
    """Read-only interface to the method index database.

    Thread-safe: uses a per-instance lock for all database operations.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._lock = __import__("threading").Lock()
        # Open in read-only mode via URI
        self._conn = sqlite3.connect(
            _readonly_uri(self._db_path),
            uri=True,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        # UDF for Cyrillic case-insensitive search. NULL-safe: modules.object_name
        # is nullable (e.g. root application/session modules), and SQLite would
        # otherwise call str.lower(None) → "user-defined function raised exception"
        # for any query that applies py_lower() to such a column (bare module_hint
        # resolution). Returning None makes the comparison NULL (row excluded),
        # which is the correct semantics.
        self._conn.create_function("py_lower", 1, lambda s: s.lower() if s is not None else None)
        # v17: casefold-префикс пути вызывающего у аудита адресатов — тот же предикат, что у хелпера.
        self._conn.create_function("py_casefold", 1, lambda s: s.casefold() if s is not None else None)
        # Capability check (Phase B): a v13 DB opened read-only BEFORE a
        # background rebuild has no calls.callee_key column. Probe once and gate
        # the exact (resolved) call-graph mode on it — otherwise get_callers must
        # not touch callee_key at all (would raise "no such column").
        self._has_callee_key = self._probe_callee_key()
        # v16 (v1.38.0): тот же приём однократной пробы — на v15-базе нет ни
        # шести новых таблиц, ни трёх новых колонок. Без гейта новый SELECT дал
        # бы sqlite3.OperationalError, который @_transient_safe деградирует в
        # None, и ЦЕЛЫЙ домен (например, подписки) молча ушёл бы в живой
        # XML-разбор ещё до пересборки. Проба читается ОДИН раз: срок жизни
        # гейта — от открытия ридера до rlm_end. Сессия, пережившая
        # `rlm_index update`, до конца жизни останется на старом наборе
        # SELECT-ов, хотя база уже v16, — осознанный размен против чтения
        # index_meta в каждом горячем маршруте; граница названа в HELPERS.md.
        self._builder_version = self._probe_builder_version()
        # v17: те же однократные пробы для колонок вида ребра и build-опции графа.
        # has_calls читается из index_meta, а не из непустоты calls: пустой, но
        # включённый граф допустим (в корректной конфигурации вызовов может не быть).
        self._has_call_kind = self._probe_calls_column("call_kind")
        self._has_callee_via = self._probe_calls_column("callee_via")
        self._has_calls_built = self._probe_calls_built()
        # Кеш раскрытия определяемых типов (см. _defined_type_members).
        self._defined_type_cache: dict[str, list[str] | None] = {}
        # v17: (снимок поколения, число запусков без статического ребра) — см.
        # count_unresolved_launches; живёт ровно одно стабильное поколение.
        self._unresolved_launches: tuple | None = None

    def _probe_callee_key(self) -> bool:
        return self._probe_calls_column("callee_key")

    def _probe_calls_column(self, column: str) -> bool:
        try:
            cols = self._conn.execute("PRAGMA table_info(calls)").fetchall()
            return any(c["name"] == column for c in cols)
        except sqlite3.Error:
            return False

    def _probe_calls_built(self) -> bool:
        """build-опция графа: только точное ``'1'`` означает включённый граф."""
        try:
            row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'has_calls'").fetchone()
            return bool(row) and row["value"] == "1"
        except sqlite3.Error:
            return False

    def _probe_builder_version(self) -> int:
        try:
            row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'builder_version'").fetchone()
            return int(row["value"]) if row and row["value"] is not None else 0
        except (sqlite3.Error, TypeError, ValueError):
            return 0

    @property
    def builder_version(self) -> int:
        """Поколение схемы, прочитанное ОДИН раз при открытии ридера.

        Публично, потому что по нему гейтятся не только SELECT-ы внутри ридера,
        но и read-time решения хелперов («канал недоступен» против «канал пуст»).
        """
        return self._builder_version

    @property
    def has_declared_composition(self) -> bool:
        """v16-таблицы и колонки объявленного состава доступны."""
        return self._builder_version >= 16

    @_transient_safe(lambda: None)
    def count_unresolved_launches(self) -> int | None:
        """Число запусков по имени без статического адресата; ``None`` — канал недоступен/транзиентен.

        Сырые строки ``background_dynamic``: вычисляемые имена, литералы неподдержанной формы и
        недоказанный контекст получателя обёртки — это кандидаты без доказанного ребра, а не
        число причин ``dynamic_name`` аудита. Считается ОДИН раз на стабильное поколение
        (``data_version``/``built_at``/``base_path``); запрос идёт по частичному индексу
        ``idx_calls_by_name`` — терм ``IN`` совпадает с его ``WHERE`` дословно, иначе планировщик
        индекс не возьмёт. Транзиентный ноль (идёт сборка) не кешируется."""
        if not self.has_call_audit:
            return None

        def _stamp(cap: dict | None) -> tuple | None:
            if cap is None or cap.get("build_in_progress") not in (None, "0"):
                return None
            if cap.get("has_calls", self._has_calls_built) is not True:
                return None
            return tuple(cap.get(k) for k in ("data_version", "built_at", "base_path"))

        before = _stamp(self.get_build_capabilities())  # вне self._lock: он не реентерабельный
        if before is None:
            return None
        with self._lock:
            cached = self._unresolved_launches
            if cached is not None and cached[0] == before:
                total = cached[1]
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM calls WHERE call_kind IN ('background', 'background_dynamic') "
                    "AND call_kind = 'background_dynamic'"
                ).fetchone()
                total = int(row[0]) if row else 0
        if _stamp(self.get_build_capabilities()) != before:
            return None
        with self._lock:
            self._unresolved_launches = (before, total)
        return total

    @_transient_safe(lambda: None)
    def is_launch_target(self, target_key: str) -> bool | None:
        """Может ли цель ``<rel_path>::метод`` быть адресатом запуска по имени (v1.42.0).

        Только экспортный метод модуля, который адресует запуск: общего (``"Модуль.Метод"``),
        менеджера (``"Справочники.X.Метод"``) и модуля объекта обработки или отчета — литерал БСП
        ``"Обработка.X.МодульОбъекта.Метод"`` (граф его не разрешает: он среди запусков без
        статического адресата). Обработчик события формы или объекта, неэкспортный метод — ``False``:
        число запусков без адресата к их нулю вызывающих отношения не имеет. ``None`` — модуль не
        найден или сбой чтения."""
        rel, sep, method_cf = target_key.rpartition("::")
        if not sep:
            return None
        with self._lock:
            mod = self._conn.execute(
                "SELECT id, category, module_type FROM modules WHERE rel_path = ?", (rel,)
            ).fetchone()
            if mod is None:
                return None
            rows = self._conn.execute(
                "SELECT name, is_export FROM methods WHERE module_id = ?", (mod["id"],)
            ).fetchall()
        cat, mtype = mod["category"], mod["module_type"]
        if not (
            (cat == "CommonModules" and mtype == "Module")
            or mtype == "ManagerModule"
            or (cat in ("DataProcessors", "Reports") and mtype == "ObjectModule")
        ):
            return False
        return any(bool(r["is_export"]) for r in rows if str(r["name"]).casefold() == method_cf)

    # --- v17: аудит адресатов (find_unresolved_calls) --------------------------------
    # Методы, читающие строки `calls`, гейтятся `has_call_audit`; каталог адресатов и контекст
    # затенения — НЕТ: они нужны живому аудиту расширений и на v16, и при --no-calls.

    @_transient_safe(lambda: None)
    def get_call_audit_catalog(self) -> dict | None:
        """Слой 'main' для классификатора: общие модули, модули менеджеров, объекты.

        ``objects`` — из ``file_paths`` по тем же поддерживаемым раскладкам, что у
        ``_find_metadata_xml``/``_iter_metadata_xml_files``: CF ``<Кат>/<Имя>.xml`` (глубина 2),
        CF ``<Кат>/<Имя>/Ext/<Hint>.xml`` (глубина 4, кроме ``Predefined.xml``), EDT
        ``<Кат>/<Имя>/<Имя>.mdo`` (глубина 3); плюс пары (категория, объект) из ``modules``.
        Пустой ``file_paths`` — ``objects=None`` (существование объекта без модулей недоказуемо),
        но известные модули сохраняются. ``None`` вместо всего результата — сбой чтения."""
        allowed = set(_CALL_MANAGER_COLLECTIONS.values())
        with self._lock:
            mod_rows = self._conn.execute(
                "SELECT mod.rel_path, mod.category, mod.object_name, mod.module_type, me.name, me.is_export "
                "FROM modules mod LEFT JOIN methods me ON me.module_id = mod.id "
                "WHERE mod.object_name IS NOT NULL AND ((mod.category = 'CommonModules' AND mod.module_type = 'Module') "
                "OR mod.module_type = 'ManagerModule')"
            ).fetchall()
            fp_rows = self._conn.execute(
                "SELECT rel_path, depth FROM file_paths WHERE depth IN (2, 3, 4) AND extension IN ('.xml', '.mdo')"
            ).fetchall()
            fp_any = self._conn.execute("SELECT 1 FROM file_paths LIMIT 1").fetchone()
            obj_rows = self._conn.execute(
                "SELECT DISTINCT category, object_name FROM modules WHERE object_name IS NOT NULL AND category IS NOT NULL"
            ).fetchall()
        common: dict[str, dict] = {}
        managers: dict[tuple[str, str], dict] = {}
        for r in mod_rows:
            rel, cat, obj, mtype, mname, exp = r[0], r[1], r[2], r[3], r[4], r[5]
            if mtype == "ManagerModule":
                if not cat:
                    continue
                entry = managers.setdefault((cat, obj.casefold()), {"paths": [], "methods": {}})
            else:
                entry = common.setdefault(obj.casefold(), {"paths": [], "methods": {}})
            if rel not in entry["paths"]:
                entry["paths"].append(rel)
            if mname is not None:
                m_cf = mname.casefold()
                entry["methods"][m_cf] = entry["methods"].get(m_cf, False) or bool(exp)
        objects: set[tuple[str, str]] | None = None
        if fp_any is not None:
            objects = set()
            for r in fp_rows:
                parts = str(r[0]).split("/")
                if not parts or parts[0] not in allowed:
                    continue
                depth = r[1]
                if depth == 2 and parts[1].lower().endswith(".xml"):
                    objects.add((parts[0], parts[1][:-4].casefold()))
                elif depth == 3 and parts[2].casefold() == f"{parts[1]}.mdo".casefold():
                    objects.add((parts[0], parts[1].casefold()))
                elif (
                    depth == 4
                    and parts[2] == "Ext"
                    and parts[3].lower().endswith(".xml")
                    and parts[3].lower() != "predefined.xml"
                ):
                    objects.add((parts[0], parts[1].casefold()))
            for r in obj_rows:
                if r[0] in allowed:
                    objects.add((r[0], str(r[1]).casefold()))
        return {"common_modules": common, "manager_modules": managers, "objects": objects}

    def _path_clause(self, path: str) -> tuple[str, list]:
        """Фильтр файла ВЫЗЫВАЮЩЕГО: casefold-префикс (тот же предикат, что у хелпера)."""
        if not path:
            return "", []
        prefix = path.casefold()
        return " AND substr(py_casefold(mod.rel_path), 1, ?) = ?", [len(prefix), prefix]

    @_transient_safe(lambda: None)
    def scan_unresolved_calls(
        self,
        module_names_cf: set[str],
        collect_unknown: bool = False,
        ambiguous_module_names_cf: set[str] | None = None,
        path: str = "",
    ) -> dict | None:
        """ОДИН проход по ``calls`` без via: кандидаты + непроверенные головы.

        Кандидат — прямой квалифицированный вызов (``call_kind IS NULL``), голова которого
        (casefold) — имя общего модуля, и ``callee_key IS NULL`` ЛИБО голова в
        ``ambiguous_module_names_cf``. ``unknown_receivers`` — прямой ``A.B`` с головой ВНЕ этих
        имён, кроме самих запускателей (они учтены как запуски): удалённый модуль либо метод
        значения — тип не доказан. ``unqualified`` — голые вызовы; ``value_methods`` — члены
        цепочки. Счётчик неизвестных считается всегда, список — только при ``collect_unknown``."""
        if not self.has_call_audit:
            return None
        ambiguous = ambiguous_module_names_cf or set()
        clause, params = self._path_clause(path)
        if clause:
            sql = (
                "SELECT c.caller_id, c.callee_name, c.line, c.call_kind, c.callee_key FROM calls c "
                "JOIN methods m ON m.id = c.caller_id JOIN modules mod ON mod.id = m.module_id "
                "WHERE c.callee_via IS NULL AND (c.call_kind IS NULL OR c.call_kind = 'member')" + clause
            )
        else:
            sql = (
                "SELECT caller_id, callee_name, line, call_kind, callee_key FROM calls "
                "WHERE callee_via IS NULL AND (call_kind IS NULL OR call_kind = 'member')"
            )
        candidates: list[dict] = []
        unknown: list[dict] = []
        unknown_count = unqualified = value_methods = 0
        with self._lock:
            for caller_id, name, line, kind, key in self._conn.execute(sql, params):
                if kind == "member":
                    value_methods += 1
                    continue
                head, dot, _rest = name.partition(".")
                if not dot:
                    if name:
                        unqualified += 1
                    continue
                head_cf = head.casefold()
                if head_cf in module_names_cf:
                    if key is None or head_cf in ambiguous:
                        candidates.append(
                            {"caller_id": caller_id, "callee_name": name, "line": line, "callee_key": key}
                        )
                    continue
                if name.casefold() in _BACKGROUND_LAUNCHER_CALLS_CF:
                    continue
                unknown_count += 1
                if collect_unknown:
                    unknown.append({"caller_id": caller_id, "callee_name": name, "line": line})
        return {
            "candidates": candidates,
            "unknown_receivers": unknown,
            "unknown_receiver_count": unknown_count,
            "unqualified": unqualified,
            "value_methods": value_methods,
        }

    @_transient_safe(lambda: None)
    def get_manager_calls(self) -> list[dict] | None:
        """Прямые вызовы через коллекцию менеджера. Запуски с ``callee_via`` читает
        ``get_launch_calls``: иначе одно фоновое ребро попало бы в оба потока."""
        if not self.has_call_audit:
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT caller_id, callee_name, line, callee_via FROM calls "
                "WHERE callee_via IS NOT NULL AND call_kind IS NULL"
            ).fetchall()
        return [{"caller_id": r[0], "callee_name": r[1], "line": r[2], "via": r[3]} for r in rows]

    @_transient_safe(lambda: None)
    def get_launch_calls(self) -> list[dict] | None:
        """Запуски по имени (терм частичного индекса — дословно)."""
        if not self.has_call_audit:
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT caller_id, callee_name, line, callee_key, callee_via, call_kind FROM calls "
                "WHERE call_kind IN ('background', 'background_dynamic')"
            ).fetchall()
        return [
            {"caller_id": r[0], "callee_name": r[1], "line": r[2], "callee_key": r[3], "via": r[4], "kind": r[5]}
            for r in rows
        ]

    @_transient_safe(lambda: None)
    def get_callers_info(self, caller_ids: list[int]) -> dict[int, dict] | None:
        """Процедура и модуль вызывающего по id метода (чанками по 500)."""
        out: dict[int, dict] = {}
        ids = sorted(set(caller_ids))
        with self._lock:
            for chunk in _chunked(ids):
                ph = ",".join("?" * len(chunk))
                for r in self._conn.execute(
                    "SELECT m.id, m.name, m.line, m.end_line, m.params, mod.rel_path, mod.category, "  # noqa: S608
                    "mod.object_name, mod.module_type, mod.form_name FROM methods m "
                    f"JOIN modules mod ON mod.id = m.module_id WHERE m.id IN ({ph})",
                    chunk,
                ):
                    out[r[0]] = {
                        "name": r[1],
                        "line": r[2],
                        "end_line": r[3],
                        "params": r[4],
                        "rel_path": r[5],
                        "category": r[6],
                        "object_name": r[7],
                        "module_type": r[8],
                        "form_name": r[9],
                    }
        return out

    @_transient_safe(lambda: None)
    def get_module_context_names(self, rel_path: str) -> set[str] | None:
        """Имена контекста модуля (casefold) из индексных таблиц — нижняя оценка для затенения.

        Реквизиты формы (``form_elements`` той же категории, объекта и формы, верхний уровень имени;
        у общей формы — (CommonForms, X, X)), реквизиты и ТЧ объекта (``object_attributes``) для модуля объекта
        и набора записей, предопределённые (``predefined_items``) для модуля менеджера. ``None`` —
        таблицы нет или сбой чтения: при ``--no-metadata`` граф может быть включён, а пустые
        таблицы отсутствия затенения НЕ доказывают — вызывающий сверяет живой описатель."""
        with self._lock:
            mod = self._conn.execute(
                "SELECT category, object_name, module_type, form_name FROM modules WHERE rel_path = ?",
                (rel_path,),
            ).fetchone()
            if mod is None:
                return None
            cat, obj, mtype, form = mod[0], mod[1], mod[2], mod[3]
            names: set[str] = set()
            if form or cat == "CommonForms":
                form_name = form or obj
                # Категория обязательна: формы Справочники.Х.Форма и Документы.Х.Форма — разные.
                for r in self._conn.execute(
                    "SELECT element_name FROM form_elements WHERE kind = 'attribute' "
                    "AND category = ? AND object_name = ? AND form_name = ?",
                    (cat, obj, form_name),
                ):
                    if r[0]:
                        names.add(str(r[0]).split(".")[0].casefold())
            elif mtype in ("ObjectModule", "RecordSetModule"):
                for r in self._conn.execute(
                    "SELECT attr_name, ts_name FROM object_attributes WHERE object_name = ? AND category = ?",
                    (obj, cat),
                ):
                    if r[1]:
                        names.add(str(r[1]).casefold())
                    elif r[0]:
                        names.add(str(r[0]).casefold())
            elif mtype == "ManagerModule":
                for r in self._conn.execute(
                    "SELECT item_name FROM predefined_items WHERE object_name = ? AND category = ?",
                    (obj, cat),
                ):
                    if r[0]:
                        names.add(str(r[0]).casefold())
        return names

    @_transient_safe(lambda: None)
    def get_call_counts(self, path: str = "") -> dict | None:
        """Агрегаты одним SQL: ``module_resolved`` — квалифицированные с ключом без via и вида;
        ``manager_calls`` — прямые через коллекцию; ``launches`` — ``background``; ``dynamic`` —
        ``background_dynamic``. Счётчики менеджера и запусков не пересекаются. Пустая ``calls``
        даёт целочисленные нули; ``None`` — только недоступность канала. ``path`` ограничивает
        файл ВЫЗЫВАЮЩЕГО тем же casefold-префиксом, что у хелпера."""
        if not self.has_call_audit:
            return None
        clause, params = self._path_clause(path)
        select = (
            "SELECT COALESCE(SUM(CASE WHEN c.callee_key IS NOT NULL AND c.callee_via IS NULL "
            "AND c.call_kind IS NULL AND instr(c.callee_name, '.') > 0 THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN c.callee_via IS NOT NULL AND c.call_kind IS NULL THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN c.call_kind = 'background' THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN c.call_kind = 'background_dynamic' THEN 1 ELSE 0 END), 0) FROM calls c"
        )
        if clause:
            select += (
                " JOIN methods m ON m.id = c.caller_id JOIN modules mod ON mod.id = m.module_id WHERE 1=1" + clause
            )
        with self._lock:
            row = self._conn.execute(select, params).fetchone()
        return {
            "module_resolved": int(row[0]),
            "manager_calls": int(row[1]),
            "launches": int(row[2]),
            "dynamic": int(row[3]),
        }

    @property
    def has_call_audit(self) -> bool:
        """Граф v17 доказуемо полон для аудита адресатов: схема v17 И граф включён сборкой.

        Все слагаемые — однократные пробы при открытии ридера: после перехода v16 → v17
        или включения графа у ранее открытого ``--no-calls`` ридера нужен новый ридер.
        """
        return self._builder_version >= 17 and self._has_call_kind and self._has_callee_via and self._has_calls_built

    @_transient_safe(lambda: None)
    def probe_call_rows(self) -> bool | None:
        """Есть ли строки в ``calls``: трехзначная O(1)-проба (v17, Д8).

        В отличие от ``has_calls`` различает доказанную пустоту (``False``) и транзиентный
        отказ чтения (``None``): по пустому включенному графу ноль вызывающих авторитетен, по
        отказу — нет."""
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM calls LIMIT 1").fetchone()
        return row is not None

    @property
    def has_calls(self) -> bool:
        """Check if the calls table has any data.

        Existence probe (``LIMIT 1``), NOT ``COUNT(*)``: find_callers_context
        reads this property on EVERY hierarchy node, and a full count scans
        ~3.7M rows (~112ms) on big ERP. ``SELECT 1 ... LIMIT 1`` is O(1).
        """
        with self._lock:
            try:
                row = self._conn.execute("SELECT 1 FROM calls LIMIT 1").fetchone()
                return row is not None
            except sqlite3.Error:
                return False

    @_transient_safe(lambda: None)
    def get_methods_by_path(self, rel_path: str) -> list[dict] | None:
        """Get all methods for a given module path.

        Returns:
            List of dicts {name, type, line, end_line, is_export, params} or None
            if the module is not in the index.
        """
        with self._lock:
            mod_row = self._conn.execute("SELECT id FROM modules WHERE rel_path = ?", (rel_path,)).fetchone()
            if mod_row is None:
                return None

            rows = self._conn.execute(
                "SELECT name, type, line, end_line, is_export, params FROM methods WHERE module_id = ? ORDER BY line",
                (mod_row["id"],),
            ).fetchall()

            return [
                {
                    "name": r["name"],
                    "type": r["type"],
                    "line": r["line"],
                    "end_line": r["end_line"],
                    "is_export": bool(r["is_export"]),
                    "params": r["params"],
                }
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def get_definitions(self, name: str, module_hint: str = "", limit: int = 50) -> dict | None:
        """Find every place a method ``name`` is defined (forward go-to-definition).

        The forward complement of the reverse call-graph lookup: a direct
        ``methods JOIN modules`` seek by name, optionally narrowed by
        ``module_hint`` (the same three forms ``find_callers`` accepts: rel_path,
        ``Документ.X`` / ``Document.X``, or a bare object name). Unlike
        ``_resolve_target_key`` this does NOT force a single result — a same-named
        method in many objects (``ОбработкаПроведения``) is the norm in 1С, so all
        candidates are returned, capped by ``limit``.

        Returns:
            ``{"rows": [...], "total": int, "truncated": bool, "slow_fallback": bool}``
            — ``rows`` capped to ``limit`` (each a raw dict; ``params`` is the
            stored string, normalised to ``list[str]`` at the helper border);
            ``total`` is **exact**; ``truncated`` flags the ``limit+1`` probe;
            ``slow_fallback`` flags the rare Cyrillic ``py_lower`` rescan.

            ``None`` on ``OperationalError`` (corrupt/missing core tables) —
            distinct from a valid empty result ``{"rows": [], "total": 0, ...}``
            ("no such method"). The helper routes ``None`` to live fallback rather
            than reporting a silent false-negative.

        Perf (EXPLAIN, builder v14, production-sized ERP indexes): the name predicate is
        ``= ? COLLATE NOCASE`` → ``SEARCH m USING idx_meth_name`` (~3 ms seek), NOT
        ``py_lower(m.name)`` which disables the index → SCAN ~700 ms.
        """
        rel_hint, category, object_name = _normalize_module_hint(module_hint)

        base = (
            "SELECT mod.rel_path, mod.category, mod.object_name, mod.module_type, "
            "m.name, m.type, m.is_export, m.line, m.end_line, m.params "
            "FROM methods m JOIN modules mod ON mod.id = m.module_id "
        )

        def _where(name_pred: str) -> tuple[str, list]:
            # Shared WHERE builder: the name predicate (``name_pred``) plus the
            # optional module_hint filter (same forms as ``_resolve_target_key``).
            # ``name`` is always the first bound param of ``name_pred``.
            clauses = [name_pred]
            params: list = [name]
            if rel_hint is not None:
                clauses.append("mod.rel_path = ?")
                params.append(rel_hint)
            elif category is not None and object_name is not None:
                clauses.append("mod.category = ? AND py_lower(mod.object_name) = py_lower(?)")
                params.extend([category, object_name])
            elif object_name is not None:
                clauses.append("py_lower(mod.object_name) = py_lower(?)")
                params.append(object_name)
            return " AND ".join(clauses), params

        with self._lock:
            try:
                # Primary: NOCASE index seek (~3 ms).
                where, params = _where("m.name = ? COLLATE NOCASE")
                sql = base + "WHERE " + where + " ORDER BY mod.rel_path, m.line LIMIT ?"
                rows = self._conn.execute(sql, [*params, limit + 1]).fetchall()

                slow_fallback = False
                # Cyrillic rescan: NOCASE folds only ASCII, so a lowercase Cyrillic
                # input misses the canonical PascalCase name. Pay one py_lower SCAN
                # ONLY on an empty result with a non-ASCII name (rare). No casefold
                # gate (it would suppress the rescan for already-lowercase input).
                if not rows and not name.isascii():
                    # Flag marks that the SCAN was PAID — set it whether or not the
                    # rescan finds rows (a missing Cyrillic name still pays the SCAN).
                    slow_fallback = True
                    where, params = _where("py_lower(m.name) = py_lower(?)")
                    sql = base + "WHERE " + where + " ORDER BY mod.rel_path, m.line LIMIT ?"
                    rows = self._conn.execute(sql, [*params, limit + 1]).fetchall()

                truncated = len(rows) > limit
                kept = rows[:limit]
                if truncated:
                    # Exact total via COUNT with the SAME predicate/hint (NOCASE
                    # seek ~3 ms) — only in the rare truncated case.
                    name_pred = "py_lower(m.name) = py_lower(?)" if slow_fallback else "m.name = ? COLLATE NOCASE"
                    cwhere, cparams = _where(name_pred)
                    csql = (
                        "SELECT COUNT(*) AS c FROM methods m JOIN modules mod ON mod.id = m.module_id WHERE " + cwhere
                    )
                    total = self._conn.execute(csql, cparams).fetchone()["c"]
                else:
                    total = len(kept)
            except sqlite3.OperationalError:
                return None

        return {
            "rows": [
                {
                    "rel_path": r["rel_path"],
                    "category": r["category"],
                    "object_name": r["object_name"],
                    "module_type": r["module_type"],
                    "name": r["name"],
                    "type": r["type"],
                    "is_export": bool(r["is_export"]),
                    "line": r["line"],
                    "end_line": r["end_line"],
                    "params": r["params"],
                }
                for r in kept
            ],
            "total": total,
            "truncated": truncated,
            "slow_fallback": slow_fallback,
        }

    def sample_method_definitions(self, name: str, limit: int = 5) -> dict | None:
        """Cheap NOCASE probe for the find_path ambiguity guard (v1.25.0).

        Returns ``{"total": int, "candidates": [{file, line, object_name,
        category, module_type}]}`` — a fast yes/no on "is this name defined in
        more than one module?" plus a small disambiguation sample. ``total > 1``
        ⇔ multi-defined (on normal 1С code = distinct modules).

        One locked round trip: a ``LIMIT (limit + 1)`` NOCASE seek
        (``idx_meth_name`` ~3 ms). If the result is NOT truncated, ``total`` is
        just ``len(rows)`` (no separate COUNT). Only when truncated do we pay a
        single ``COUNT(*)`` — with the SAME ``methods JOIN modules`` predicate as
        the SELECT, so orphan ``methods`` rows without a ``modules`` row can't
        inflate ``total`` past what ``candidates`` could ever show (keeps the
        ``{total, candidates}`` contract consistent, cf. ``get_definitions``).

        NOCASE-only — NO ``py_lower`` fallback: the guard must never pay a
        Cyrillic SCAN, so a lowercase / case-mismatched Cyrillic input simply
        yields ``total == 0`` (guard stays OFF — deliberate, documented).

        ``None`` on ``OperationalError`` (corrupt/missing core table), like
        ``get_definitions`` — the caller treats ``None`` as guard-OFF, so "index
        broken" is never conflated with "no such method" (``total == 0``).
        """
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT mod.rel_path, mod.object_name, mod.category, mod.module_type, m.line "
                    "FROM methods m JOIN modules mod ON mod.id = m.module_id "
                    "WHERE m.name = ? COLLATE NOCASE ORDER BY mod.rel_path, m.line LIMIT ?",
                    (name, limit + 1),
                ).fetchall()
                if len(rows) > limit:
                    total = self._conn.execute(
                        "SELECT COUNT(*) AS c FROM methods m JOIN modules mod ON mod.id = m.module_id "
                        "WHERE m.name = ? COLLATE NOCASE",
                        (name,),
                    ).fetchone()["c"]
                else:
                    total = len(rows)
            except sqlite3.OperationalError:
                return None
            return {
                "total": int(total),
                "candidates": [
                    {
                        "file": r["rel_path"],
                        "line": r["line"],
                        "object_name": r["object_name"],
                        "category": r["category"],
                        "module_type": r["module_type"],
                    }
                    for r in rows[:limit]
                ],
            }

    @_transient_safe(lambda: None)
    def get_outline_data(self, rel_path: str) -> dict | None:
        """Atomically read everything needed to build a module outline tree.

        One lock, three reads (module row + regions + methods **incl. ``loc``**) so
        the helper can rebuild the ``#Область`` tree without touching
        ``get_methods_by_path`` (whose contract omits ``loc``).

        Returns:
            ``{"module": {category, object_name, module_type} | None,
               "regions": [{name, line, end_line}],
               "methods": [{name, type, is_export, line, end_line, loc}]}``

            * ``module`` is ``None`` when ``rel_path`` is not in ``modules`` (a
              valid "not indexed" answer — the helper routes it to live fallback).
            * ``regions`` ``end_line`` may be NULL (unclosed ``#Область``).

            ``None`` (sentinel) when ``regions`` is missing/unreadable
            (``OperationalError`` on an old pre-v8 index, or corrupt core) —
            distinct from a valid empty ``regions`` list ("flat module, 0
            regions"). The helper routes the sentinel to live fallback so it never
            builds a silently-incomplete outline.
        """
        with self._lock:
            try:
                mod_row = self._conn.execute(
                    "SELECT id, category, object_name, module_type, mtime, size FROM modules WHERE rel_path = ?",
                    (rel_path,),
                ).fetchone()
                if mod_row is None:
                    return {"module": None, "regions": [], "methods": []}
                mid = mod_row["id"]
                reg_rows = self._conn.execute(
                    "SELECT name, line, end_line FROM regions WHERE module_id = ? ORDER BY line",
                    (mid,),
                ).fetchall()
                meth_rows = self._conn.execute(
                    "SELECT name, type, is_export, line, end_line, loc FROM methods WHERE module_id = ? ORDER BY line",
                    (mid,),
                ).fetchall()
            except sqlite3.OperationalError:
                return None  # regions table absent (old index) or corrupt core → go live
            return {
                "module": {
                    "category": mod_row["category"],
                    "object_name": mod_row["object_name"],
                    "module_type": mod_row["module_type"],
                    # v1.45.0 (Д14): mtime/size строки модуля — модуль без процедур, совпадающий с диском,
                    # отвечается индексом, а не признаётся устаревшим (`file_matches_index_stat`).
                    "mtime": mod_row["mtime"],
                    "size": mod_row["size"],
                },
                "regions": [{"name": r["name"], "line": r["line"], "end_line": r["end_line"]} for r in reg_rows],
                "methods": [
                    {
                        "name": r["name"],
                        "type": r["type"],
                        "is_export": bool(r["is_export"]),
                        "line": r["line"],
                        "end_line": r["end_line"],
                        "loc": r["loc"],
                    }
                    for r in meth_rows
                ],
            }

    def _resolve_target_key(self, proc_name: str, module_hint: str) -> str | None:
        """Resolve a query target to a single stable ``callee_key`` (or None).

        Exact mode only (requires ``self._has_callee_key``). The target of a
        ``get_callers`` query has no caller_module_id, so the build-time
        ``local`` tier is inapplicable — the target is resolved by module
        identity instead:

          - with ``module_hint`` → normalize it (rel_path / category+object_name
            / bare object_name) and find the module carrying ``proc_name``;
          - without hint → exact only if ``proc_name`` is an exported method of a
            common module AND unique across the whole DB.

        Returns ``_make_callee_key(rel_path, proc_name)`` when the target maps to
        exactly one module; otherwise None (→ name-based fallback).
        """
        if not self._has_callee_key:
            return None
        rel_hint, category, object_name = _normalize_module_hint(module_hint)
        rel_paths: list[str]
        if rel_hint is not None:
            rows = self._conn.execute(
                "SELECT DISTINCT mod.rel_path FROM methods m JOIN modules mod ON mod.id = m.module_id "
                "WHERE mod.rel_path = ? AND py_lower(m.name) = py_lower(?)",
                (rel_hint, proc_name),
            ).fetchall()
            rel_paths = [r["rel_path"] for r in rows]
        elif category is not None and object_name is not None:
            rows = self._conn.execute(
                "SELECT DISTINCT mod.rel_path FROM methods m JOIN modules mod ON mod.id = m.module_id "
                "WHERE mod.category = ? AND py_lower(mod.object_name) = py_lower(?) "
                "AND py_lower(m.name) = py_lower(?)",
                (category, object_name, proc_name),
            ).fetchall()
            rel_paths = [r["rel_path"] for r in rows]
        elif object_name is not None:
            rows = self._conn.execute(
                "SELECT DISTINCT mod.rel_path FROM methods m JOIN modules mod ON mod.id = m.module_id "
                "WHERE py_lower(mod.object_name) = py_lower(?) AND py_lower(m.name) = py_lower(?)",
                (object_name, proc_name),
            ).fetchall()
            rel_paths = [r["rel_path"] for r in rows]
        else:
            # No hint — exact ONLY if the name is GLOBALLY UNIQUE across the whole
            # DB AND that single method is an exported common-module method. A
            # same-named method ANYWHERE else (local object method, form, another
            # module) makes the name ambiguous → NOT exact, so name-based fallback
            # preserves recall instead of silently pinning the common-module target
            # and dropping resolved local edges (plan §Консьюмеры п.1).
            rows = self._conn.execute(
                "SELECT mod.rel_path, mod.category, mod.module_type, m.is_export "
                "FROM methods m JOIN modules mod ON mod.id = m.module_id "
                "WHERE py_lower(m.name) = py_lower(?) LIMIT 2",
                (proc_name,),
            ).fetchall()
            rel_paths = []
            if len(rows) == 1:
                r = rows[0]
                if r["is_export"] and r["category"] == "CommonModules" and r["module_type"] == "Module":
                    rel_paths = [r["rel_path"]]
        if len(rel_paths) == 1:
            return _make_callee_key(rel_paths[0], proc_name)
        return None

    @_transient_safe(lambda: None)
    def get_callers(
        self,
        proc_name: str,
        module_hint: str = "",
        offset: int = 0,
        limit: int = 50,
        *,
        name_only: bool = False,
    ) -> dict | None:
        """Find callers of a procedure/function using the call graph index.

        Returns a dict matching the find_callers_context format:
        {
            "callers": [{file, caller_name, caller_is_export, line, object_name,
                         category, module_type}],
            "_meta": {total_callers, returned, offset, has_more,
                      exact_available, exact_rows, fallback_rows}
        }

        Exact (resolved) mode: when the schema has ``callee_key`` and the target
        resolves to exactly one module, callers are matched precisely on
        ``callee_key`` (collisions from same-named methods elsewhere are dropped),
        plus any still-unresolved (``callee_key IS NULL``) name matches kept for
        recall. ``_meta`` reports ``exact_rows`` vs ``fallback_rows`` so the
        consumer can tell precise edges from heuristic ones. When the column is
        absent (v13 DB read before rebuild) exact mode is off
        (``exact_available=False``) and the legacy name-based query runs.

        Only the MAIN configuration's edges: modules of nearby extensions are not in the
        index. ``find_callers_context`` merges their live call layer (v1.42.0, Д8) AFTER
        these rows, built from ``get_call_resolution_maps`` so the keys match byte-for-byte.

        ``name_only`` (v1.42.0) — поиск по имени без точного режима. Его включает хелпер графа,
        когда цель без подсказки неоднозначна ВНЕ индекса: имя уникально в основной конфигурации,
        но одноименная процедура объявлена в соседнем расширении.

        v17: члены цепочки (``call_kind='member'``) и вычисляемые запуски в выдачу не попадают, кроме
        ``<…>.Менеджер.М(`` — кандидата по имени (``edge_exact=False``, ``call_kind='call'``): в режиме
        по имени без ``module_hint``, в точном — только у цели в модуле менеджера (``_graph_kind_clause``).

        Returns None if the calls table has no data.
        """
        with self._lock:
            try:
                # Existence check, NOT a full COUNT(*) (which scans ~3.7M rows
                # ~112ms on big ERP — see perf fix v1.16.0). get_callers is called
                # per node in find_call_hierarchy, so this must be O(1).
                exists_row = self._conn.execute("SELECT 1 FROM calls LIMIT 1").fetchone()
                if exists_row is None:
                    return None
            except sqlite3.Error:
                return None

            # Indexed name-match clause (single source: _callee_match_clause →
            # _callee_short_expr). Replaces the old leading-wildcard
            # ``= ? OR LIKE '%.name'`` (full scan) — bare names hit
            # idx_calls_callee_short, dotted input hits idx_calls_callee. Shared
            # verbatim by every match site below so the planner uses the index.
            match_sql, match_param = _callee_match_clause(proc_name, "c.callee_name")
            # v17: вид ребра. На v16-базе колонки нет — не читаем её вовсе, все строки 'call'.
            kind_col = ", c.call_kind AS call_kind" if self._has_call_kind else ""

            # v17: допустимые строки графа — прямой вызов и запуск со статическим адресатом (плюс
            # член цепочки `<…>.Менеджер.М(` — см. _graph_kind_clause). Одного callee_key IS NULL
            # недостаточно: эвристика по имени выбирает ВСЕ ключи NULL и снова приписала бы
            # `Объект.ОМ.Метод()` (член цепочки) общему модулю `ОМ`.
            def _kind_ok(prefix: str, manager_member: bool) -> str:
                return _graph_kind_clause(prefix, manager_member) if self._has_call_kind else ""

            def _call_kind(r) -> str:
                return "background" if self._has_call_kind and r["call_kind"] == "background" else "call"

            # --- Exact (resolved) mode ---------------------------------------
            exact_key = None if name_only else self._resolve_target_key(proc_name, module_hint)
            if exact_key is not None:
                kind_ok = _kind_ok("c.", _is_manager_module_key(exact_key))
                base_select = _exact_callers_base_select(kind_col)
                # v1.45.0 (Д5): неэкспортную процедуру зовут только по имени без точки внутри своего
                # модуля (и из заимствованного модуля расширения — точное ребро слоя): у такой цели
                # строки без ключа «по имени» — вызовы ДРУГИХ процедур (общих модулей, значений).
                non_export = self._is_non_export_target(exact_key, proc_name)
                # Унарный «+» у `callee_key IS NULL` (в странице через _exact_callers_page_sql и в
                # подсчете ниже) запрещает брать по этому терму индекс, значения он не меняет. SQLite без
                # stat4 оценивает IS NULL средним stat1 и не знает, что строк без ключа — половина
                # таблицы: на статистике индексов ERP планировщик иначе выбирал idx_calls_callee_key и
                # перебирал все строки без ключа (~1 с на запрос) вместо единиц строк по
                # idx_calls_callee_short.
                if non_export:
                    query = base_select + f"WHERE c.callee_key = ?{kind_ok}" + _CALLERS_PAGE_TAIL
                    where_params: tuple = (exact_key,)
                else:
                    query = _exact_callers_page_sql(kind_col, match_sql, kind_ok)
                    where_params = (exact_key, match_param)

                # По callee_key членов цепочки и вычисляемых запусков нет по инварианту
                # резолвера (их ключ всегда NULL), поэтому точный счёт фильтра не требует.
                exact_cnt_row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM calls WHERE callee_key = ?", (exact_key,)
                ).fetchone()
                exact_rows = exact_cnt_row["cnt"] if exact_cnt_row else 0
                if non_export:
                    fallback_rows = 0
                else:
                    fb_cnt_row = self._conn.execute(
                        f"SELECT COUNT(*) AS cnt FROM calls c WHERE +c.callee_key IS NULL AND {match_sql}{kind_ok}",
                        (match_param,),
                    ).fetchone()
                    fallback_rows = fb_cnt_row["cnt"] if fb_cnt_row else 0
                total_callers = exact_rows + fallback_rows

                rows = self._conn.execute(query, (*where_params, limit, offset)).fetchall()
                callers = [
                    {
                        "file": r["rel_path"],
                        "caller_name": r["caller_name"],
                        "caller_is_export": bool(r["caller_is_export"]),
                        "line": r["call_line"],
                        "object_name": r["object_name"],
                        "category": r["category"],
                        "module_type": r["module_type"],
                        # Additive per-edge precision flag (v1.19.0, for find_path):
                        # True ⇔ this edge matched the stable callee_key, False ⇔
                        # kept by name recall (callee_key IS NULL). _meta aggregates
                        # cannot carry this per-row, so find_path reads it here.
                        "edge_exact": bool(r["edge_callee_key"] is not None and r["edge_callee_key"] == exact_key),
                        "call_kind": _call_kind(r),
                    }
                    for r in rows
                ]
                exact_meta = {
                    "total_callers": total_callers,
                    "returned": len(callers),
                    "offset": offset,
                    "has_more": (offset + limit) < total_callers,
                    "exact_available": True,
                    "target_exact": True,
                    "target_key": exact_key,
                    "exact_rows": exact_rows,
                    "fallback_rows": fallback_rows,
                }
                if non_export:
                    exact_meta["non_export_target"] = True
                return {"callers": callers, "_meta": exact_meta}

            # --- Fallback (name-based) mode — legacy behavior ----------------
            # Match callers by method name via the shared indexed clause; for a
            # bare proc_name this also covers qualified "Module.proc_name" edges.
            # Член цепочки `<…>.Менеджер.М(` здесь — кандидат только без подсказки. С подсказкой цель не
            # разрешилась (объект неоднозначен или не найден), и получатель `Менеджер` к ней не относится;
            # фильтр `hint.%` ниже такую строку не отсек бы при подсказке `Менеджер`/`Manager`, а слой
            # расширений с неразрешенной подсказкой не подмешивается вовсе — ответы обязаны совпадать.
            kind_ok = _kind_ok("c.", not module_hint)
            kind_ok_bare = _kind_ok("", not module_hint)
            query = f"""
                SELECT
                    c.line AS call_line,
                    c.callee_name,
                    m.name AS caller_name,
                    m.is_export AS caller_is_export,
                    mod.rel_path,
                    mod.object_name,
                    mod.category,
                    mod.module_type{kind_col}
                FROM calls c
                JOIN methods m ON m.id = c.caller_id
                JOIN modules mod ON mod.id = m.module_id
                WHERE ({match_sql}){kind_ok}
            """
            params_list: list = [match_param]
            named_non_export = False

            if module_hint:
                # Filter by callee qualification: match qualified "hint.proc"
                # OR unqualified "proc" (ambiguous — could belong to hint module)
                escaped_hint = _escape_for_sql_like(module_hint)
                query += " AND (c.callee_name LIKE ? ESCAPE '\\' OR c.callee_name = ? COLLATE NOCASE)"
                params_list.append(f"{escaped_hint}.%")
                params_list.append(proc_name)

                # Scope narrowing: non-export or form → callers only in same file
                target = self._conn.execute(
                    """SELECT m.is_export, mod.is_form, mod.rel_path
                       FROM methods m JOIN modules mod ON mod.id = m.module_id
                       WHERE m.name = ? COLLATE NOCASE
                         AND mod.object_name = ? COLLATE NOCASE""",
                    [proc_name, module_hint],
                ).fetchone()
                if target and (not target["is_export"] or target["is_form"]):
                    query += " AND mod.rel_path = ?"
                    params_list.append(target["rel_path"])
                    if not target["is_export"]:
                        # v1.45.0 (Д5): у неэкспортной цели в своём файле — только вызовы без точки.
                        query += " AND instr(c.callee_name, '.') = 0"
                        named_non_export = True

            # Count total
            _t0 = time.monotonic()
            if not module_hint:
                # Fast path: COUNT on calls table only. Unaliased column → matches
                # idx_calls_callee_short (bare) / idx_calls_callee (dotted).
                count_sql, count_param = _callee_match_clause(proc_name, "callee_name")
                count_query = f"SELECT COUNT(*) AS cnt FROM calls WHERE ({count_sql}){kind_ok_bare}"
                count_row = self._conn.execute(count_query, [count_param]).fetchone()
            else:
                # Exact path: COUNT via JOIN (precise, with module filter)
                count_query = f"SELECT COUNT(*) AS cnt FROM ({query})"
                count_row = self._conn.execute(count_query, params_list).fetchone()
            _t_count = time.monotonic() - _t0
            total_callers = count_row["cnt"] if count_row else 0

            # Fetch page
            query += " ORDER BY mod.rel_path, call_line LIMIT ? OFFSET ?"
            params_list.extend([limit, offset])

            _t0 = time.monotonic()
            rows = self._conn.execute(query, params_list).fetchall()
            _t_rows = time.monotonic() - _t0

            logger.debug(
                "get_callers: proc=%s count_time=%.2fs rows_time=%.2fs total=%d returned=%d",
                proc_name,
                _t_count,
                _t_rows,
                total_callers,
                len(rows),
            )

            callers = [
                {
                    "file": r["rel_path"],
                    "caller_name": r["caller_name"],
                    "caller_is_export": bool(r["caller_is_export"]),
                    "line": r["call_line"],
                    "object_name": r["object_name"],
                    "category": r["category"],
                    "module_type": r["module_type"],
                    # Name-based fallback: no edge resolved to a stable key.
                    "edge_exact": False,
                    "call_kind": _call_kind(r),
                }
                for r in rows
            ]

            named_meta = {
                "total_callers": total_callers,
                "returned": len(callers),
                "offset": offset,
                "has_more": (offset + limit) < total_callers,
                # Name-based fallback: schema may support exact mode
                # (exact_available) but the target was not uniquely resolved,
                # so every returned row is heuristic (name match).
                "exact_available": self._has_callee_key,
                "target_exact": False,
                "exact_rows": 0,
                "fallback_rows": total_callers,
            }
            if named_non_export:
                named_meta["non_export_target"] = True
            return {"callers": callers, "_meta": named_meta}

    def _is_non_export_target(self, exact_key: str, proc_name: str) -> bool:
        """v1.45.0 (Д5): цель точного режима — неэкспортная процедура (ни одно её объявление в модуле
        ключа не экспортное). Нет объявления — ``False``: прежний ответ. Вызывается под ``self._lock``."""
        rel_path = exact_key.rsplit("::", 1)[0]
        row = self._conn.execute(
            "SELECT MAX(m.is_export) AS exp, COUNT(*) AS cnt FROM methods m JOIN modules mod ON mod.id = m.module_id "
            "WHERE mod.rel_path = ? AND py_lower(m.name) = py_lower(?)",
            (rel_path, proc_name),
        ).fetchone()
        return bool(row and row["cnt"] and not row["exp"])

    @_transient_safe(lambda: None)
    def get_call_resolution_maps(self) -> dict | None:
        """Карты разрешения ребер для живого слоя вызовов расширений (v17, Д8).

        ``common_exported`` и ``managers`` — те же построители, что у резолвера ``_bulk_insert``
        (``_build_common_exported``/``_build_manager_modules``): ключ ребра расширения совпадает с
        ключом индекса побайтно. ``modules_by_identity`` — ``(категория, casefold(объект),
        тип_модуля, casefold(форма))`` → ``rel_path``; повтор тождества (две физические копии)
        дает ``None``, а не произвольный последний путь. ``None`` целиком — граф недоступен."""
        if not self.has_call_audit:
            return None
        with self._lock:
            common = _build_common_exported(self._conn)
            managers = _build_manager_modules(self._conn)
            by_identity: dict[tuple[str, str, str, str], str | None] = {}
            for r in self._conn.execute("SELECT rel_path, category, object_name, module_type, form_name FROM modules"):
                key = (r[1] or "", (r[2] or "").casefold(), r[3] or "", (r[4] or "").casefold())
                by_identity[key] = None if key in by_identity else r[0]
        return {"common_exported": common, "managers": managers, "modules_by_identity": by_identity}

    @_transient_safe(lambda: None)
    def resolve_target_identity(self, proc_name: str, module_hint: str = "") -> str | None:
        """Public, LOCKED wrapper over ``_resolve_target_key`` (v1.19.0).

        ``_resolve_target_key`` is an INTERNAL, lockless SQL helper: ``get_callers``
        and ``get_inbound_edges`` already call it while holding ``self._lock`` (a
        plain ``threading.Lock``, NOT an ``RLock`` — re-acquiring would deadlock).
        Callers running OUTSIDE the reader lock (e.g. ``find_path`` in
        ``bsl_helpers``) must use THIS method, never the lockless internal directly.

        Returns ``"<rel_path>::<casefold(proc_name)>"`` when the target maps to
        exactly one module; otherwise None (ambiguous / no exact mode / old index).
        """
        with self._lock:
            return self._resolve_target_key(proc_name, module_hint)

    @_transient_safe(list)
    def get_inbound_edges(self, proc_name: str, module_hint: str = "") -> list[dict]:
        """Non-call inbound edges into ``proc_name`` (the 1C control-flow graph).

        A method is reached not only from code (``calls`` → ``get_callers``) but
        also via four declarative sources, all resolved through the SAME
        ``callee_key`` identity space used by the call graph:

          * ``cfe_override``  — an extension CFE-override (``&Перед``/``&После``/
            ``&Вместо``) that wraps the method;
          * ``form_event``    — a form element/event whose handler IS the method;
          * ``subscription``  — an EventSubscription whose handler IS the method;
          * ``scheduled_job`` — a ScheduledJob whose handler IS the method.

        Contract (v1.19.0): ALWAYS returns ``list[dict]`` (NEVER None — an empty
        list means "no non-call edges", so ``find_call_hierarchy`` can blindly
        merge it). Each row::

            {edge_type, source_name, source_kind, detail, file, line,
             caller_name, object_name, category, target_key: str|None, resolved: bool}

        ``resolved=True`` ⇔ matched on the stable ``target_key``; ``False`` ⇔
        matched by name only (recall path). Mirroring ``get_callers``, even in
        exact mode we keep name-matched-but-unresolved rows (``resolved=False``):
        extension-only indexes store ``extension_overrides.source_path == ""`` and
        a subscription whose ``handler_module`` does not resolve in ``modules`` —
        dropping them would silently lose edges.

        ``COLLATE NOCASE`` folds ONLY ASCII, so Cyrillic method names are compared
        in Python via ``.casefold()`` (the method in ``target_key`` is already
        casefold'd by ``_make_callee_key``). No-op safe: each block is guarded by
        ``try/except sqlite3.OperationalError`` so old indexes simply add nothing.
        """
        edges: list[dict] = []
        proc_cf = proc_name.casefold()
        with self._lock:
            # Resolve the target identity ONCE (lockless internal — we hold the
            # lock). exact_key = "<rel_path>::<casefold(method)>" or None.
            try:
                exact_key = self._resolve_target_key(proc_name, module_hint)
            except sqlite3.Error:
                exact_key = None
            target_rel_path = exact_key.rsplit("::", 1)[0] if exact_key is not None else None

            # --- (1) cfe_override — reverse, scan of the SMALL overrides table ---
            # No index fits our filter (idx_eo_source=source_module_id;
            # idx_eo_method=COLLATE NOCASE, which does not fold Cyrillic), so we
            # mirror get_extension_overrides: read rows, filter in Python casefold.
            try:
                rows = self._conn.execute(
                    "SELECT object_name, source_path, target_method, annotation, "
                    "extension_name, extension_method, ext_module_path, ext_line "
                    "FROM extension_overrides"
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for r in rows:
                if (r["target_method"] or "").casefold() != proc_cf:
                    continue
                src_path = (r["source_path"] or "").replace("\\", "/")
                resolved = bool(
                    exact_key is not None
                    and src_path != ""
                    and target_rel_path is not None
                    and src_path.casefold() == target_rel_path.casefold()
                )
                edges.append(
                    {
                        "edge_type": "cfe_override",
                        "source_name": r["extension_name"],
                        "source_kind": "Extension",
                        "detail": r["annotation"],
                        "file": r["ext_module_path"],
                        "line": r["ext_line"],
                        "caller_name": r["extension_method"],
                        "object_name": r["object_name"],
                        "category": None,
                        "target_key": exact_key if resolved else None,
                        "resolved": resolved,
                    }
                )

            # --- (2) form_event — reverse, two steps (handler is BARE, in form) ---
            frow = None
            if exact_key is not None and target_rel_path is not None:
                try:
                    frow = self._conn.execute(
                        "SELECT object_name, category, form_name FROM modules WHERE rel_path = ? AND is_form = 1",
                        (target_rel_path,),
                    ).fetchone()
                except sqlite3.OperationalError:
                    frow = None
            if frow is not None:
                # Authoritative form context: emit ONLY this form's matching
                # handlers (exact, resolved=True). object_name/form_name come from
                # modules so they are precise; match the BARE handler in Python.
                try:
                    handlers = self._conn.execute(
                        "SELECT object_name, category, form_name, element_name, event, handler, file "
                        "FROM form_elements WHERE kind = 'handler' AND object_name = ? AND form_name = ?",
                        (frow["object_name"], frow["form_name"]),
                    ).fetchall()
                except sqlite3.OperationalError:
                    handlers = []
                _form_resolved = True
            elif exact_key is not None:
                # Target resolved to a NON-form module → it CANNOT be a form event
                # handler (handlers are bare procedures living IN the form module).
                # Skip the scan entirely. PERF (v1.19.0 fix): the old recall branch
                # ran a FULL form_elements scan PER NODE; on a wide include_triggers
                # tree (dozens of nodes) over a big config (~250K form_elements) that
                # was O(nodes × rows) → seconds-to-minutes. Most expanded nodes resolve
                # to common/object modules, so this skip removes the dominant cost.
                handlers = []
                _form_resolved = False
            else:
                # Truly unknown target (no exact key): name-narrow in SQL via the
                # Cyrillic-aware py_lower UDF (returns ONLY name-matches), NOT a
                # fetch-all + Python loop. resolved=False (recall path).
                try:
                    handlers = self._conn.execute(
                        "SELECT object_name, category, form_name, element_name, event, handler, file "
                        "FROM form_elements WHERE kind = 'handler' AND py_lower(handler) = py_lower(?)",
                        (proc_name,),
                    ).fetchall()
                except sqlite3.OperationalError:
                    handlers = []
                _form_resolved = False
            for h in handlers:
                if (h["handler"] or "").casefold() != proc_cf:
                    continue
                elem = h["element_name"] or "[form]"
                edges.append(
                    {
                        "edge_type": "form_event",
                        "source_name": h["form_name"],
                        "source_kind": "Form",
                        "detail": f"{elem}.{h['event']}",
                        "file": h["file"],
                        "line": None,
                        "caller_name": h["handler"],
                        "object_name": h["object_name"],
                        "category": h["category"],
                        "target_key": exact_key if _form_resolved else None,
                        "resolved": _form_resolved,
                    }
                )

            # --- (3)+(4) subscription / scheduled_job — FORWARD resolve (cheaper) ---
            # handler_module is the common module's object_name (not rel_path);
            # handler_procedure is BARE. Resolve forward with one LEFT JOIN. The
            # filter is handler_procedure<>'' (NOT handler_module<>'' — that would
            # drop dotless handlers, builder allows handler_module=""); the module
            # condition lives in the ON clause so a non-resolving module yields a
            # NULL rel_path row instead of a dropped one (recall). Forward cleanly
            # distinguishes same-named handlers in different common modules, so a
            # row that provably resolves to a DIFFERENT module is dropped.
            #
            # PERF (v1.19.0 fix): the handler_procedure name-match is pushed into the
            # SQL WHERE via py_lower(...) — WITHOUT it the LEFT JOIN computed
            # py_lower(object_name) over every CommonModule for EVERY subscription
            # (then filtered by name in Python), ~4s per call on ERP → ~250s across a
            # 60-node include_triggers tree. Now only the 0–few subscriptions whose
            # handler_procedure matches get joined. Cyrillic-aware (py_lower, not
            # COLLATE NOCASE). The Python casefold check below stays as cheap safety.
            for edge_type, source_kind, table, alias in (
                ("subscription", "EventSubscription", "event_subscriptions", "es"),
                ("scheduled_job", "ScheduledJob", "scheduled_jobs", "sj"),
            ):
                detail_col = "es.event" if alias == "es" else "''"
                try:
                    rows = self._conn.execute(
                        f"SELECT {alias}.name AS name, {detail_col} AS detail, "  # noqa: S608
                        f"{alias}.handler_module AS handler_module, "
                        f"{alias}.handler_procedure AS handler_procedure, "
                        f"{alias}.file AS file, mod.rel_path AS rel_path "
                        f"FROM {table} {alias} "
                        "LEFT JOIN modules mod ON mod.category='CommonModules' "
                        "  AND mod.module_type='Module' "
                        f"  AND {alias}.handler_module <> '' "
                        f"  AND py_lower(mod.object_name)=py_lower({alias}.handler_module) "
                        f"WHERE {alias}.handler_procedure <> '' "
                        f"  AND py_lower({alias}.handler_procedure)=py_lower(?)",
                        (proc_name,),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                for r in rows:
                    if (r["handler_procedure"] or "").casefold() != proc_cf:
                        continue
                    rel_path = r["rel_path"]
                    cand_key = _make_callee_key(rel_path, r["handler_procedure"]) if rel_path else None
                    if exact_key is not None and cand_key is not None and cand_key != exact_key:
                        # Provably a DIFFERENT module's handler → not our target.
                        continue
                    resolved = bool(exact_key is not None and cand_key is not None and cand_key == exact_key)
                    edges.append(
                        {
                            "edge_type": edge_type,
                            "source_name": r["name"],
                            "source_kind": source_kind,
                            "detail": r["detail"] or "",
                            "file": r["file"],
                            "line": None,
                            "caller_name": r["handler_procedure"],
                            "object_name": r["handler_module"],
                            "category": "CommonModules" if rel_path else None,
                            "target_key": cand_key if resolved else None,
                            "resolved": resolved,
                        }
                    )
        return edges

    def get_exports_by_path(self, rel_path: str) -> list[dict] | None:
        """Get exported methods for a given module path.

        Returns:
            List of dicts {name, type, line, end_line, params} or None
            if the module is not in the index.
        """
        with self._lock:
            mod_row = self._conn.execute("SELECT id FROM modules WHERE rel_path = ?", (rel_path,)).fetchone()
            if mod_row is None:
                return None

            rows = self._conn.execute(
                "SELECT name, type, line, end_line, params "
                "FROM methods WHERE module_id = ? AND is_export = 1 ORDER BY line",
                (mod_row["id"],),
            ).fetchall()

            return [
                {
                    "name": r["name"],
                    "type": r["type"],
                    "line": r["line"],
                    "end_line": r["end_line"],
                    "params": r["params"],
                }
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def get_register_movements(self, document_name: str) -> list[dict] | None:
        """Get register movements for a given document.

        Returns list of {register_name, source, file, evidence, kind} or None if
        table empty/missing.

        v16: ``evidence`` — ограниченный фрагмент кода, доказавший строку; ``kind``
        заполнен ТОЛЬКО у ``source='unresolved'``. На индексе v15 обеих колонок
        НЕТ, поэтому SELECT гейтится поколением, а оба поля приходят ``None``:
        правило «строка из индекса несёт доказательство» было бы прямым
        противоречием с решением обслуживать открытый v15 старым SELECT-ом.
        """
        with self._lock:
            try:
                rows = self._conn.execute(
                    _MOVEMENTS_SELECT_SQL(self.has_declared_composition, "document_name"),
                    (document_name,),
                ).fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                try:
                    cnt = self._conn.execute("SELECT COUNT(*) AS cnt FROM register_movements").fetchone()
                    if cnt and cnt["cnt"] == 0:
                        return None
                except sqlite3.Error:
                    return None

            # Read-time noise scrub (v1.27.0): drop code-extracted rows whose register name is
            # really a Движения collection-method (Записать/Очистить/…). Cleans pre-existing
            # indexes built before the lookahead fix WITHOUT a rebuild, and centrally covers
            # every consumer of this reader (find_register_movements + get_object_profile's
            # registers section). Only source=="code" is filtered — erp_mechanism/manager_table/
            # adapted come from quoted-name regexes and are trusted. Empty/missing table → None
            # is decided above, so an all-noise document returns [] (authoritative), never None.
            return [
                {
                    "register_name": r["register_name"],
                    "source": r["source"],
                    "file": r["file"],
                    "evidence": _row_opt(r, "evidence"),
                    "kind": _row_opt(r, "kind"),
                }
                for r in rows
                if not (r["source"] == "code" and (r["register_name"] or "").lower() in _MOVEMENT_METHOD_NOISE)
            ]

    @_transient_safe(lambda: None)
    def get_register_writers(self, register_name: str) -> list[dict] | None:
        """Get documents that write to a given register.

        Returns list of {document_name, source, file} or None if table empty/missing.

        v1.49.0 (Д11, У4): имя регистра — без учёта регистра букв и в кириллице (``py_lower`` с обеих сторон, как у
        ``get_declared_register_records``); прежде ``COLLATE NOCASE`` складывал только латиницу.
        """
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT document_name, source, file FROM register_movements "
                    "WHERE py_lower(register_name) = py_lower(?) AND source <> 'unresolved'",
                    (register_name,),
                ).fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                try:
                    cnt = self._conn.execute("SELECT COUNT(*) AS cnt FROM register_movements").fetchone()
                    if cnt and cnt["cnt"] == 0:
                        return None
                except sqlite3.Error:
                    return None

            # Read-time consistency with get_register_movements: a reverse lookup by a noise
            # method-name (get_register_writers("Записать")) must not surface code-rows from a
            # pre-existing index. Filter code-source rows when the QUERIED name is stop-set;
            # non-code sources (real quoted-name mechanisms) are kept.
            arg_is_noise = (register_name or "").lower() in _MOVEMENT_METHOD_NOISE
            return [
                {"document_name": r["document_name"], "source": r["source"], "file": r["file"]}
                for r in rows
                if not (arg_is_noise and r["source"] == "code")
            ]

    @_transient_safe(lambda: None)
    def get_roles(
        self, object_name: str, details_limit: int = _ROLE_DETAILS_DEFAULT, *, primary_head: str | None = None
    ) -> list[dict] | None:
        """Get roles that grant rights to a given object (BROAD literal substring).

        Returns list of {role_name, object, rights, file, matched_objects,
        rights_by_object, details_truncated} or None if role_rights table is
        empty/missing.

        v1.49.0 (Д4, П4): ``object`` и ``rights`` строки — одна пара: ``object`` — точный объект
        ``<Голова>.<object_name>`` (``primary_head`` — голова категории ссылки запроса), если он среди
        совпадений роли, иначе первое совпадение; ``rights`` — полные права ИМЕННО этого объекта (прежде —
        объединение прав всех совпадений). Все совпадения — ``matched_objects``/``rights_by_object``.
        v1.51.0: точного нет — первый по имени член объекта запроса (``<Голова>.<object_name>.…``), иначе прежний
        выбор; в выборке объект запроса и его члены идут первыми (ярусы ``_RoleGroupBuilder``).

        **v1.34.0 — literal substring, а не SQL-wildcard.** Легальные ``_``/``%`` в
        имени 1С (``тст_Смета``) раньше работали как SQL-метасимволы и давали
        ложноположительный recall; теперь они экранируются так же, как в
        ``get_roles_exact``. Регистровая семантика ветки не меняется
        (``py_lower`` с обеих сторон), и это публикуется отдельным машинным полем
        хелпера.

        ``details_limit`` — bounded sample distinct-пар ``(object, right)``;
        нормализуется тем же тотальным нормализатором, что и на helper-границе,
        поэтому прямой вызов ридера не может обойти cap 0..100.
        """
        effective, _warning = _normalize_role_details_limit(details_limit)
        with self._lock:
            try:
                like_q = "%" + _escape_for_sql_like(object_name) + "%"
                cursor = self._conn.execute(
                    "SELECT role_name, object_name, right_name, file FROM role_rights "
                    "WHERE py_lower(object_name) LIKE py_lower(?) ESCAPE '\\'",
                    (like_q,),
                )
                # Итерируем cursor вместо fetchall: broad-запрос на боевой базе
                # даёт ~346K строк, и материализовать их в памяти незачем.
                builder = _RoleGroupBuilder(effective, primary_name=object_name, primary_head=primary_head)
                for r in cursor:
                    builder.add(r["role_name"], r["object_name"], r["right_name"], r["file"])
            except sqlite3.OperationalError:
                return None

            if builder.is_empty():
                # Check if the table has any data at all
                try:
                    cnt = self._conn.execute("SELECT COUNT(*) AS cnt FROM role_rights").fetchone()
                    if cnt and cnt["cnt"] == 0:
                        return None
                except sqlite3.Error:
                    return None

            return builder.result()

    @_transient_safe(lambda: None)
    def get_roles_exact(
        self, object_ref: str, include_members: bool = False, *, details_limit: int = _ROLE_DETAILS_DEFAULT
    ) -> list[dict] | None:
        """Roles granting rights to an EXACT object ref — no substring false-positives.

        Where ``get_roles`` matches ``object_name LIKE '%name%'`` (so ``Document.Заказ``
        pulls in ``Document.ЗаказПоставщику`` and ``Document.X`` pulls in ``Document.XYZ``),
        this matches ``role_rights.object_name`` against the canonical English ref
        (e.g. ``Document.ЗаказПоставщику``) exactly. Read-only; no schema/builder bump.

        Args:
            object_ref: canonical English ``Type.Name`` ref (see ``_CATEGORY_TO_TYPE_PREFIX``).
            include_members: when ``True`` also include member rights whose ``object_name``
                starts with ``<ref>.`` (e.g. ``Document.X.TabularSection.Y.Attribute.Z``).
                Default ``False`` = object-level grants only.

        Returns:
            Grouped ``[{role_name, object, rights:[...], file}]`` (same shape as
            ``get_roles``), or ``None`` if the ``role_rights`` table is empty/missing.
            ``[]`` when the table is present but no role grants the exact ref.
        """
        effective, _warning = _normalize_role_details_limit(details_limit)
        with self._lock:
            try:
                if include_members:
                    # Escape LIKE wildcards in the ref so a literal '_' or '%' (both legal in
                    # 1C identifiers, e.g. тст_Смета) cannot act as a wildcard and over-match a
                    # near-homonym's member grants. The trailing '.%' stays the intended wildcard;
                    # the '=' branch is exact (no LIKE) and needs no escaping.
                    like_prefix = object_ref.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    cursor = self._conn.execute(
                        "SELECT role_name, object_name, right_name, file FROM role_rights "
                        "WHERE object_name = ? COLLATE NOCASE OR object_name LIKE ? || '.%' ESCAPE '\\'",
                        (object_ref, like_prefix),
                    )
                else:
                    cursor = self._conn.execute(
                        "SELECT role_name, object_name, right_name, file FROM role_rights "
                        "WHERE object_name = ? COLLATE NOCASE",
                        (object_ref,),
                    )
                # v1.34.0 — итерируем cursor вместо `fetchall()`, ровно как это уже
                # делает `get_roles`. Заявленная граница `O(roles * details_limit)`
                # относится к СЕРИАЛИЗАЦИИ результата; пиковая память при `fetchall()`
                # оставалась `O(role_rights)`, а `include_members=True` (его включает
                # `get_object_profile(sections=["roles"])`) как раз и тянет ВСЕ
                # member-гранты объекта — на боевой базе это сотни тысяч строк, и cap
                # применялся только ПОСЛЕ их материализации.
                builder = _RoleGroupBuilder(effective)
                for r in cursor:
                    builder.add(r["role_name"], r["object_name"], r["right_name"], r["file"])
            except sqlite3.OperationalError:
                return None

            if builder.is_empty():
                # Distinguish empty table (→ None, caller marks unavailable) from
                # "table has data but exact ref matched nothing" (→ [], authoritative).
                try:
                    cnt = self._conn.execute("SELECT COUNT(*) AS cnt FROM role_rights").fetchone()
                    if cnt and cnt["cnt"] == 0:
                        return None
                except sqlite3.Error:
                    return None

            return builder.result()

    @_transient_safe(lambda: None)
    def get_enum_values(self, enum_name: str) -> dict | None:
        """Get enum definition from the index.

        Args:
            enum_name: Enum name (or fragment, case-insensitive). v1.46.0 (Д19): строка с ТОЧНЫМ именем — первой,
                иначе прежний выбор — первая, чьё имя содержит запрос.

        Returns:
            Dict with name, synonym, values, file — or None if table missing / not found.
        """
        with self._lock:
            try:
                rows = self._conn.execute("SELECT name, synonym, values_json, source_file FROM enum_values").fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                return None

            name_lower = enum_name.lower()
            # v1.46.0 (Д19, П9): точное имя (нормализация `lower()`, как у UDF `py_lower`) — ПЕРВЫМ проходом; затем
            # прежний перебор «первая строка, чьё имя СОДЕРЖИТ запрос» (порядок таблицы). Прежде на точном имени
            # отвечало чужое перечисление, если его строка шла раньше (`СтавкиНДС` → `СпособыЗаполненияСтавкиНДС`).
            rows = sorted(rows, key=lambda r: r["name"].lower() != name_lower)
            for r in rows:
                if name_lower in r["name"].lower():
                    values = []
                    try:
                        values = json.loads(r["values_json"]) if r["values_json"] else []
                    except (ValueError, TypeError):
                        pass
                    return {
                        "name": r["name"],
                        "synonym": r["synonym"] or "",
                        "values": values,
                        "file": r["source_file"] or "",
                    }

            # Table exists but enum not found — return error, don't fallback
            return {"error": f"Перечисление '{enum_name}' не найдено"}

    @_transient_safe(lambda: None)
    def get_startup_meta(self) -> dict | None:
        """Get cached startup metadata for fast rlm_start.

        Returns dict with source_format, shallow_bsl_count, config_role,
        config_name, extension_prefix, extension_purpose, has_configuration_xml —
        or None if required keys are missing.
        """
        with self._lock:
            meta: dict[str, str | None] = {}
            required_keys = ("source_format", "shallow_bsl_count")
            for key in (
                "source_format",
                "shallow_bsl_count",
                "config_role",
                "config_name",
                "extension_prefix",
                "extension_purpose",
                "has_configuration_xml",
            ):
                row = self._conn.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
                meta[key] = row["value"] if row else None

            # Required keys must be present
            if any(meta.get(k) is None for k in required_keys):
                return None

            return meta

    @_transient_safe(list)
    def get_detected_prefixes(self) -> list[str]:
        """Return detected custom prefixes from index_meta, or empty list."""
        with self._lock:
            row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'detected_prefixes'").fetchone()
            if row and row["value"]:
                try:
                    return json.loads(row["value"])
                except (json.JSONDecodeError, TypeError):
                    return []
            return []

    @_transient_safe(lambda: None)
    def get_declared_base_path(self) -> str | None:
        """База, которую индекс ЗАЯВЛЯЕТ о себе, — одним узким чтением ``index_meta``.

        Отдельно от ``get_build_capabilities`` СОЗНАТЕЛЬНО: тот отдаёт ``None`` на
        ЛЮБОЙ негодности переписи (нечитаемый ``built_at``, отсутствующий
        ``bsl_count``, не-``0|1`` флаг), и тогда идентичность оставалась НЕсуженной —
        хотя сам ``base_path`` при этом читается прекрасно. Принадлежность базе —
        вопрос строго более простой, чем доказуемость поколения, и не должен зависеть
        от исправности остальных ключей.

        ``None`` = индекс базу не заявил (ключа нет либо он пуст) — это не
        опровержение идентичности, а её отсутствие; судить по нему нельзя.
        """
        with self._lock:
            row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'base_path'").fetchone()
        value = row["value"] if row is not None else None
        return value if isinstance(value, str) and value else None

    @_transient_safe(lambda: None)
    def get_build_capabilities(self) -> dict | None:
        """Снимок доказуемости индекса: build-опции + фактическое поколение (v1.34.0).

        Успешный SELECT НЕ является сертификатом того, что домен был включён при
        build и покрывает фактический current root. Этот метод одним чтением
        отдаёт то, чем такое доказательство только и может быть построено:

        * ``has_synonyms`` / ``has_metadata`` — включённая build-ОПЦИЯ (не полнота);
        * ``bsl_count`` — сколько BSL-файлов builder ОБНАРУЖИЛ;
        * ``modules_count`` — сколько реально попало в ``modules``;
        * ``base_path`` / ``built_at`` / ``build_in_progress`` — идентичность и
          состояние сборки;
        * ``data_version`` (``PRAGMA data_version``) — ловит writer, успевший
          полностью завершиться между двумя снимками.

        Схема, lock-файл, builder и ``get_statistics``/``get_index_info`` не
        меняются. Метод НЕ кешируется: каждый public query-set, чьи строки
        претендуют на exact/current-root coverage, обрамляется ДВУМЯ такими
        чтениями. Транзиентный отказ (``@_transient_safe``) и невалидные строки
        дают ``None`` — метод ничего не угадывает и не выпускает ``ValueError``.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM index_meta WHERE key IN "
                "('has_synonyms','has_metadata','has_calls','bsl_count','base_path','built_at','build_in_progress')"
            ).fetchall()
            meta = {r["key"]: r["value"] for r in rows}
            modules_row = self._conn.execute("SELECT COUNT(*) AS n FROM modules").fetchone()
            data_version_row = self._conn.execute("PRAGMA data_version").fetchone()

        def _flag(key: str, default: bool) -> bool | None:
            raw = meta.get(key)
            if raw is None:
                return default  # legacy-индекс без ключа — действующий дефолт
            if raw in ("0", "1"):
                return raw == "1"
            return None  # присутствующее, но не 0|1 — не угадываем

        has_synonyms = _flag("has_synonyms", True)
        has_metadata = _flag("has_metadata", False)
        # v17: build-опция графа. Legacy-индекс без ключа — прежний дефолт True, чтобы не
        # менять ответы других хелперов; для v17 сам гейт аудита — однократная проба ридера.
        has_calls = _flag("has_calls", True)
        if has_synonyms is None or has_metadata is None or has_calls is None:
            return None

        raw_bsl = meta.get("bsl_count")
        if raw_bsl is None:
            return None
        try:
            bsl_count = int(raw_bsl)
        except (TypeError, ValueError):
            return None

        base = meta.get("base_path")
        built_at = meta.get("built_at")
        if not base or built_at is None:
            return None
        try:
            float(built_at)
        except (TypeError, ValueError):
            return None

        return {
            "has_synonyms": has_synonyms,
            "has_metadata": has_metadata,
            "has_calls": has_calls,
            "bsl_count": bsl_count,
            "modules_count": int(modules_row["n"]) if modules_row is not None else 0,
            "base_path": base,
            "built_at": str(built_at),
            "build_in_progress": meta.get("build_in_progress"),
            "data_version": (data_version_row[0] if data_version_row is not None else None),
        }

    @_transient_safe(lambda: None)
    def get_all_modules(self) -> list[dict] | None:
        """Return all modules from the index for fast _index_state init.

        v1.46.0 (Д5): в порядке пути (``ORDER BY rel_path``; BINARY-сравнение SQLite — порядок кодовых точек).
        Прежде порядок был порядком вставки — завершения потоков сборки и истории ``update`` (точечное
        обновление вставляет строки изменённых модулей в конец), — а он становится порядком каталога сессии:
        проход ``find_by_type``/``find_module`` без имени, «первый точный модуль» омонима.

        Returns:
            list of dicts {rel_path, category, object_name, module_type, form_name}.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT rel_path, category, object_name, module_type, form_name FROM modules ORDER BY rel_path"
            ).fetchall()
            return [
                {
                    "rel_path": r["rel_path"],
                    "category": r["category"],
                    "object_name": r["object_name"],
                    "module_type": r["module_type"],
                    "form_name": r["form_name"],
                }
                for r in rows
            ]

    # ------------------------------------------------------------------
    # File navigation (Level-4: file_paths table)
    # ------------------------------------------------------------------
    @property
    def has_file_paths(self) -> bool:
        """Check if file_paths table exists and has data."""
        with self._lock:
            try:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM file_paths").fetchone()
                return row is not None and row["cnt"] > 0
            except sqlite3.OperationalError:
                return False

    @_transient_safe(lambda: None)
    def glob_files(self, pattern: str) -> list[str] | None:
        """Resolve a glob pattern from the index.

        Returns sorted list of POSIX-relative paths, or None if the pattern
        is not supported (caller should fall back to FS).
        """
        strategy = _can_index_glob(pattern)
        if strategy is None:
            return None
        kind, params = strategy
        explicit = _glob_explicit_extension(kind, params)
        if explicit is not None and explicit.lower() not in _FILE_NAV_EXTENSIONS:
            # Таких файлов в навигационном индексе нет ПО ПОСТРОЕНИЮ: [] был бы ложным
            # нулём. None — честный ответ файловой системы (вызывающий идёт в pathlib.glob).
            return None
        with self._lock:
            try:
                if kind == "by_extension":
                    rows = self._conn.execute(
                        "SELECT rel_path FROM file_paths WHERE extension = ? ORDER BY rel_path",
                        (params["ext"],),
                    ).fetchall()
                elif kind == "under_prefix":
                    prefix = params["prefix"]
                    rows = self._conn.execute(
                        "SELECT rel_path FROM file_paths WHERE rel_path LIKE ? ESCAPE '\\' ORDER BY rel_path",
                        (_escape_for_sql_like(prefix) + "/%",),
                    ).fetchall()
                elif kind == "dir_file":
                    dir_pat = params["dir"]
                    fname = params["file"]
                    rows = self._conn.execute(
                        # Ровно ОДИН уровень под `Dir` (`*` не пересекает `/`), как у
                        # pathlib: прежний `LIKE 'Dir/%'` пропускал любую глубину, и
                        # `Documents/*/ObjectModule.bsl` на CF отдавал `…/Ext/…`.
                        "SELECT rel_path FROM file_paths WHERE dir_path LIKE ? ESCAPE '\\'"
                        " AND dir_path NOT LIKE ? ESCAPE '\\' AND filename = ? ORDER BY rel_path",
                        (_escape_for_sql_like(dir_pat) + "/%", _escape_for_sql_like(dir_pat) + "/%/%", fname),
                    ).fetchall()
                elif kind == "exact":
                    rows = self._conn.execute(
                        "SELECT rel_path FROM file_paths WHERE rel_path = ?",
                        (params["path"],),
                    ).fetchall()
                elif kind == "prefix_recursive_ext":
                    prefix = params["prefix"]
                    ext = params["ext"]
                    rows = self._conn.execute(
                        "SELECT rel_path FROM file_paths WHERE rel_path LIKE ? ESCAPE '\\' AND extension = ?"
                        " ORDER BY rel_path",
                        (_escape_for_sql_like(prefix) + "/%", ext),
                    ).fetchall()
                elif kind == "under_prefix_ext":
                    dir_name = params["dir_name"]
                    ext = params["ext"]
                    rows = self._conn.execute(
                        # Граница КОМПОНЕНТА: `Dir` на любой глубине, включая верхний
                        # уровень и файлы прямо в `Dir`. Прежний `dir_path LIKE '%/Dir/%'`
                        # требовал компонент ДО и ПОСЛЕ `Dir` — категории метаданных лежат
                        # на верхнем уровне, и живые фолбэки подписок/регламентных заданий
                        # получали молчаливый ноль.
                        "SELECT rel_path FROM file_paths WHERE ('/' || dir_path || '/') LIKE ? ESCAPE '\\'"
                        " AND extension = ? ORDER BY rel_path",
                        (f"%/{_escape_for_sql_like(dir_name)}/%", ext),
                    ).fetchall()
                elif kind == "name_exact":
                    # `**/Name.ext` — ТОЧНОЕ имя файла, а не префикс (индекс
                    # `idx_fp_filename` — NOCASE, регистровая семантика та же, что у
                    # прежнего `LIKE`).
                    rows = self._conn.execute(
                        "SELECT rel_path FROM file_paths WHERE filename = ? COLLATE NOCASE ORDER BY rel_path",
                        (params["filename"],),
                    ).fetchall()
                elif kind == "name_wildcard":
                    # `**/Name.*` — точка обязательна: `ИмяДругое.xml` маске не отвечает.
                    rows = self._conn.execute(
                        "SELECT rel_path FROM file_paths WHERE filename LIKE ? ESCAPE '\\' ORDER BY rel_path",
                        (_escape_for_sql_like(params["name_prefix"]) + ".%",),
                    ).fetchall()
                else:
                    return None
            except sqlite3.OperationalError:
                return None

        return [r["rel_path"] for r in rows]

    def tree_paths(self, prefix: str, max_depth: int) -> list[str] | None:
        """Get file paths for tree rendering from the index.

        Args:
            prefix: Directory prefix (POSIX), empty string for root.
            max_depth: Maximum depth relative to prefix.

        Returns sorted list of POSIX-relative paths, or None if table missing.
        """
        with self._lock:
            try:
                if prefix and prefix != ".":
                    # Normalize prefix
                    prefix = prefix.replace("\\", "/").strip("/")
                    base_depth = prefix.count("/") + 1
                    rows = self._conn.execute(
                        "SELECT rel_path FROM file_paths WHERE rel_path LIKE ? ESCAPE '\\' AND depth <= ?"
                        " ORDER BY rel_path",
                        (_escape_for_sql_like(prefix) + "/%", base_depth + max_depth),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        "SELECT rel_path FROM file_paths WHERE depth <= ? ORDER BY rel_path",
                        (max_depth,),
                    ).fetchall()
            except sqlite3.OperationalError:
                return None

        return [r["rel_path"] for r in rows]

    def find_files_indexed(self, name: str, limit: int = 100) -> list[str] | None:
        """Find files by substring match using the index.

        Ranking: exact filename > prefix filename > substring filename > substring path.

        Returns sorted list of POSIX-relative paths, or None if table missing.
        """
        if not name:
            return None
        with self._lock:
            try:
                # Cyrillic-aware: py_lower() UDF folds case for Unicode too (SQLite
                # LIKE/NOCASE fold ASCII only). NO SQL LIMIT — Python ranking (below)
                # needs ALL matches, иначе расширённый py_lower-набор вытолкнет
                # качественный exact/prefix с длинным путём за окно ДО ранжирования
                # (mirror search_objects; ORDER BY и так сканирует всё — LIMIT не экономил).
                # %/_ в name экранируются (ESCAPE '\') → литеральный поиск, а не SQL-
                # wildcard: иначе '%'/'_'/один символ дают match-all и SQL вытягивает
                # все ~110K строк до Python-постфильтра.
                needle_sql = "%" + _escape_for_sql_like(name) + "%"
                rows = self._conn.execute(
                    "SELECT rel_path, filename "
                    "FROM file_paths "
                    "WHERE py_lower(filename) LIKE py_lower(?) ESCAPE '\\' "
                    "   OR py_lower(rel_path) LIKE py_lower(?) ESCAPE '\\' "
                    "ORDER BY length(rel_path), rel_path",
                    (needle_sql, needle_sql),
                ).fetchall()
            except sqlite3.OperationalError:
                return None

        # Python-side ranking: exact filename > prefix > substring filename > substring path
        needle_lower = name.lower()
        ranked: list[tuple[int, str]] = []
        for r in rows:
            fn = r["filename"].lower()
            rp = r["rel_path"].lower()
            if fn == needle_lower:
                rank = 0
            elif fn.startswith(needle_lower):
                rank = 1
            elif needle_lower in fn:
                rank = 2
            elif needle_lower in rp:
                rank = 3
            else:
                continue
            ranked.append((rank, r["rel_path"]))
        ranked.sort(key=lambda x: (x[0], len(x[1]), x[1]))
        return [rp for _, rp in ranked[:limit]]

    @_transient_safe(_zero_stats)
    def get_statistics(self) -> dict:
        """Get summary statistics about the index.

        Returns:
            dict with keys: modules, methods, calls, exports, built_at,
            config_name, config_version, source_format, has_metadata,
            event_subscriptions, scheduled_jobs, functional_options.
        """
        with self._lock:
            stats: dict = {}

            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM modules").fetchone()
            stats["modules"] = row["cnt"] if row else 0

            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM methods").fetchone()
            stats["methods"] = row["cnt"] if row else 0

            try:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM calls").fetchone()
                stats["calls"] = row["cnt"] if row else 0
            except sqlite3.Error:
                stats["calls"] = 0

            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM methods WHERE is_export = 1").fetchone()
            stats["exports"] = row["cnt"] if row else 0

            # built_at from meta
            meta_row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'built_at'").fetchone()
            stats["built_at"] = float(meta_row["value"]) if meta_row else None

            # Configuration metadata from index_meta
            for key in (
                "config_name",
                "config_version",
                "config_synonym",
                "config_vendor",
                "source_format",
                "config_role",
                "has_metadata",
                "has_fts",
                "bsl_count",
                "builder_version",
            ):
                meta_row = self._conn.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
                stats[key] = meta_row["value"] if meta_row else None

            # Convert stringly-typed flags to proper booleans
            for flag in ("has_fts", "has_metadata"):
                stats[flag] = stats.get(flag) == "1"

            # Convert bsl_count to int
            if stats.get("bsl_count") is not None:
                stats["bsl_count"] = int(stats["bsl_count"])

            # Level-2 metadata counts
            for table in ("event_subscriptions", "scheduled_jobs", "functional_options"):
                try:
                    row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()  # noqa: S608
                    stats[table] = row["cnt"] if row else 0
                except sqlite3.Error:
                    stats[table] = 0

            # Level-3 counts
            for table in ("role_rights", "register_movements", "enum_values", "subsystem_content"):
                try:
                    row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()  # noqa: S608
                    stats[table] = row["cnt"] if row else 0
                except sqlite3.Error:
                    stats[table] = 0

            # Level-5: integration metadata counts
            for table in ("http_services", "web_services", "xdto_packages"):
                try:
                    row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()  # noqa: S608
                    stats[table] = row["cnt"] if row else 0
                except sqlite3.Error:
                    stats[table] = 0

            # Level-4: file navigation
            try:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM file_paths").fetchone()
                stats["file_paths"] = row["cnt"] if row else 0
            except sqlite3.Error:
                stats["file_paths"] = 0

            # Level-6: object synonyms
            try:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM object_synonyms").fetchone()
                stats["object_synonyms"] = row["cnt"] if row else 0
            except sqlite3.Error:
                stats["object_synonyms"] = 0

            # Level-7: regions and module headers
            for table in ("regions", "module_headers"):
                try:
                    row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()  # noqa: S608
                    stats[table] = row["cnt"] if row else 0
                except sqlite3.Error:
                    stats[table] = 0

            # Level-8: extension overrides
            try:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM extension_overrides").fetchone()
                stats["extension_overrides"] = row["cnt"] if row else 0
            except sqlite3.Error:
                stats["extension_overrides"] = 0

            # Level-9: form elements
            try:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM form_elements").fetchone()
                stats["form_elements"] = row["cnt"] if row else 0
            except sqlite3.Error:
                stats["form_elements"] = 0

            # Level-11: object attributes and predefined items
            for table in ("object_attributes", "predefined_items"):
                try:
                    row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()  # noqa: S608
                    stats[table] = row["cnt"] if row else 0
                except sqlite3.Error:
                    stats[table] = 0

            # Level-12 (v1.9.0): metadata_references + 3 specialised tables
            for table in (
                "metadata_references",
                "exchange_plan_content",
                "defined_types",
                "characteristic_types",
                "metadata_code_usages",
            ):
                try:
                    row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()  # noqa: S608
                    stats[table] = row["cnt"] if row else 0
                except sqlite3.Error:
                    stats[table] = 0

            # v16 (Задача 11 + Задачи 7/8): объявленный состав конфигурации
            for table in (
                "declared_register_records",
                "role_flags",
                "role_exclusions",
                "common_module_props",
                "constants",
                "templates",
            ):
                try:
                    row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM {table}").fetchone()  # noqa: S608
                    stats[table] = row["cnt"] if row else 0
                except sqlite3.Error:
                    stats[table] = 0

            # Git acceleration info
            meta_row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'git_head_commit'").fetchone()
            stats["git_head_commit"] = meta_row["value"] if meta_row else None
            # Live check: git available at base_path right now?
            bp_row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'base_path'").fetchone()
            bp = bp_row["value"] if bp_row else None
            stats["git_accelerated"] = stats["git_head_commit"] is not None and bp is not None and _git_available(bp)

            return stats

    @property
    def has_fts(self) -> bool:
        """Check if the FTS5 full-text search index exists."""
        with self._lock:
            try:
                row = self._conn.execute("SELECT COUNT(*) AS cnt FROM methods_fts").fetchone()
                return row is not None and row["cnt"] > 0
            except sqlite3.OperationalError:
                return False

    @_transient_safe(list)
    def search_methods(self, query: str, limit: int = 30) -> list[dict]:
        """FTS5 full-text search for methods by substring.

        Uses trigram tokenizer for substring matching with BM25 ranking.

        Args:
            query: Search query (substring match).
            limit: Max results (default 30).

        Returns:
            List of dicts ordered by relevance. Empty list if FTS not built.
        """
        if not query or not query.strip():
            return []
        with self._lock:
            try:
                # Wrap query in quotes for trigram substring matching
                fts_query = '"' + query.replace('"', '""') + '"'
                rows = self._conn.execute(
                    "SELECT "
                    "  m.name, m.type, m.is_export, m.line, m.end_line, m.params, "
                    "  mod.rel_path AS module_path, mod.object_name, "
                    "  methods_fts.rank "
                    "FROM methods_fts "
                    "JOIN methods m ON m.id = methods_fts.rowid "
                    "JOIN modules mod ON mod.id = m.module_id "
                    "WHERE methods_fts MATCH ? "
                    "ORDER BY methods_fts.rank "
                    "LIMIT ?",
                    (fts_query, limit),
                ).fetchall()

                return [
                    {
                        "name": r["name"],
                        "type": r["type"],
                        "is_export": bool(r["is_export"]),
                        "line": r["line"],
                        "end_line": r["end_line"],
                        "params": r["params"],
                        "module_path": r["module_path"],
                        "object_name": r["object_name"],
                        "rank": r["rank"],
                    }
                    for r in rows
                ]
            except sqlite3.OperationalError:
                return []

    @_transient_safe(lambda: None)
    def search_objects(self, query: str, limit: int = 50) -> list[dict] | None:
        """Search objects by business name (synonym) or technical name.

        Uses py_lower() UDF for Cyrillic case-insensitive LIKE.
        Python-side 4-level ranking: exact name > prefix > synonym substring > category.

        Args:
            query: Search query (case-insensitive substring).
            limit: Max results (default 50).

        Returns:
            Ranked list of dicts, or None if table missing.
        """
        with self._lock:
            try:
                if not query or not query.strip():
                    # Empty query: alphabetical listing
                    rows = self._conn.execute(
                        "SELECT object_name, category, synonym, file "
                        "FROM object_synonyms "
                        "ORDER BY category, object_name LIMIT ?",
                        (limit,),
                    ).fetchall()
                else:
                    q = query.strip()
                    # %/_ экранируются (ESCAPE '\') → литеральный поиск, а не SQL-
                    # wildcard: иначе '%'/'_' матчат ВСЁ, а ранжирование (else: rank=3)
                    # вернуло бы произвольные объекты вместо литерального совпадения.
                    like_q = f"%{_escape_for_sql_like(q)}%"
                    # No SQL LIMIT — full scan is <15ms on 15K rows,
                    # Python ranking needs ALL matches to guarantee
                    # exact name (rank 0) is never lost.
                    rows = self._conn.execute(
                        "SELECT object_name, category, synonym, file "
                        "FROM object_synonyms "
                        "WHERE py_lower(synonym) LIKE py_lower(?) ESCAPE '\\' "
                        "   OR py_lower(object_name) LIKE py_lower(?) ESCAPE '\\'",
                        (like_q, like_q),
                    ).fetchall()

                if not query or not query.strip():
                    return [
                        {
                            "object_name": r["object_name"],
                            "category": r["category"],
                            "synonym": r["synonym"],
                            "file": r["file"],
                        }
                        for r in rows
                    ]

                # Python-side ranking
                q_lower = query.strip().lower()
                ranked: list[tuple[int, str, str, dict]] = []
                for r in rows:
                    d = {
                        "object_name": r["object_name"],
                        "category": r["category"],
                        "synonym": r["synonym"],
                        "file": r["file"],
                    }
                    name_lower = r["object_name"].lower()
                    synonym_lower = r["synonym"].lower()

                    if name_lower == q_lower:
                        rank = 0  # exact object_name
                    elif name_lower.startswith(q_lower):
                        rank = 1  # prefix object_name
                    elif (
                        q_lower in synonym_lower.split(": ", 1)[-1]
                        if ": " in synonym_lower
                        else q_lower in synonym_lower
                    ):
                        rank = 2  # substring in raw synonym (after prefix)
                    else:
                        rank = 3  # substring in category prefix
                    ranked.append((rank, r["category"], r["object_name"], d))

                ranked.sort(key=lambda x: (x[0], x[1], x[2]))
                return [item[3] for item in ranked[:limit]]

            except sqlite3.OperationalError:
                return None

    @_transient_safe(lambda: None)
    def count_objects(self, query: str, current_prefix: str | None = None) -> dict | None:
        """COUNT по ТОМУ ЖЕ WHERE, что у ``search_objects`` (v1.34.0).

        Предикат повторяет ``search_objects`` дословно: count и list обязаны судить
        одним условием, иначе на запросах с SQL-метасимволами они разошлись бы.
        v1.40.0: прежняя оговорка «соседний ``count_regions`` без экранирования»
        снята — пары ``search_regions``/``count_regions``/``group_regions`` и
        ``search_module_headers``/``count_module_headers`` выровнены тем же каноном
        ``_like_contains`` + ``ESCAPE``, одновременно у всех членов.

        ``limit`` на count не влияет — считается ПОЛНЫЙ набор, а не срез
        ``ranked[:limit]``.

        ``current_prefix`` (POSIX-relative component-prefix фактического
        ``current_config_root``) делит СУЩЕСТВУЮЩУЮ колонку ``object_synonyms.file``
        без материализации строк: колонки ``rel_path`` в этой таблице НЕТ. Предикат
        границы — ``file = prefix OR file LIKE escaped(prefix) || '/%'`` с тем же
        экранированием, что у остальных literal-LIKE маршрутов, поэтому ``ext`` не
        матчится с ``ext2``. Split описывает только ФАКТИЧЕСКИЕ строки таблицы и
        полноту НЕ сертифицирует.

        Returns: ``{"total": int, "current_root": int|None}`` или ``None``.
        """
        with self._lock:
            try:
                params: list = []
                if not query or not query.strip():
                    where = "1=1"
                else:
                    like_q = f"%{_escape_for_sql_like(query.strip())}%"
                    where = (
                        "(py_lower(synonym) LIKE py_lower(?) ESCAPE '\\' "
                        "OR py_lower(object_name) LIKE py_lower(?) ESCAPE '\\')"
                    )
                    params = [like_q, like_q]
                row = self._conn.execute(f"SELECT COUNT(*) AS n FROM object_synonyms WHERE {where}", params).fetchone()
                total = int(row["n"]) if row is not None else 0
                current_root = None
                prefix = (current_prefix or "").strip().strip("/")
                if prefix:
                    scoped = self._conn.execute(
                        f"SELECT COUNT(*) AS n FROM object_synonyms "
                        f"WHERE {where} AND (file = ? OR file LIKE ? ESCAPE '\\')",
                        [*params, prefix, _escape_for_sql_like(prefix) + "/%"],
                    ).fetchone()
                    current_root = int(scoped["n"]) if scoped is not None else 0
                return {"total": total, "current_root": current_root}
            except sqlite3.OperationalError:
                return None

    @_transient_safe(lambda: None)
    def search_regions(self, query: str, limit: int = 200) -> list[dict] | None:
        """Search code regions (#Область) by name substring.

        Returns:
            List of dicts, or None if table missing.
        """
        with self._lock:
            try:
                if not query or not query.strip():
                    rows = self._conn.execute(
                        "SELECT r.name, r.line, r.end_line, "
                        "m.rel_path AS module_path, m.object_name, m.category "
                        "FROM regions r "
                        "JOIN modules m ON m.id = r.module_id "
                        "ORDER BY r.name LIMIT ?",
                        (limit,),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        "SELECT r.name, r.line, r.end_line, "
                        "m.rel_path AS module_path, m.object_name, m.category "
                        "FROM regions r "
                        "JOIN modules m ON m.id = r.module_id "
                        "WHERE py_lower(r.name) LIKE py_lower(?) ESCAPE '\\' "
                        "LIMIT ?",
                        (_like_contains(query.strip()), limit),
                    ).fetchall()
                return [
                    {
                        "name": r["name"],
                        "line": r["line"],
                        "end_line": r["end_line"],
                        "module_path": r["module_path"],
                        "object_name": r["object_name"],
                        "category": r["category"],
                    }
                    for r in rows
                ]
            except sqlite3.OperationalError:
                return None

    @_transient_safe(lambda: None)
    def search_module_headers(self, query: str, limit: int = 200) -> list[dict] | None:
        """Search module header comments by substring.

        Returns:
            List of dicts, or None if table missing.
        """
        with self._lock:
            try:
                if not query or not query.strip():
                    rows = self._conn.execute(
                        "SELECT m.rel_path AS module_path, m.object_name, "
                        "m.category, mh.header_comment "
                        "FROM module_headers mh "
                        "JOIN modules m ON m.id = mh.module_id "
                        "ORDER BY (mh.header_comment = ''), m.rel_path "
                        "LIMIT ?",
                        (limit,),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        "SELECT m.rel_path AS module_path, m.object_name, "
                        "m.category, mh.header_comment "
                        "FROM module_headers mh "
                        "JOIN modules m ON m.id = mh.module_id "
                        "WHERE py_lower(mh.header_comment) LIKE py_lower(?) ESCAPE '\\' "
                        "ORDER BY (mh.header_comment = ''), m.rel_path "
                        "LIMIT ?",
                        (_like_contains(query.strip()), limit),
                    ).fetchall()
                return [
                    {
                        "module_path": r["module_path"],
                        "object_name": r["object_name"],
                        "category": r["category"],
                        "header_comment": r["header_comment"],
                    }
                    for r in rows
                ]
            except sqlite3.OperationalError:
                return None

    @_transient_safe(lambda: None)
    def count_regions(self, query: str = "") -> int | None:
        """COUNT of code regions matching ``query`` (same WHERE as search_regions).

        Index-side total — does NOT include live extension rows. None if the
        ``regions`` table is missing (как у search_regions).
        """
        with self._lock:
            try:
                # JOIN modules mirrors search_regions exactly: the INNER JOIN drops
                # orphaned region rows (module_id w/o a modules row) so the count
                # never diverges from len(search_regions(q, limit=huge)).
                if not query or not query.strip():
                    row = self._conn.execute(
                        "SELECT COUNT(*) FROM regions r JOIN modules m ON m.id = r.module_id"
                    ).fetchone()
                else:
                    row = self._conn.execute(
                        "SELECT COUNT(*) FROM regions r JOIN modules m ON m.id = r.module_id "
                        "WHERE py_lower(r.name) LIKE py_lower(?) ESCAPE '\\'",
                        (_like_contains(query.strip()),),
                    ).fetchone()
                return int(row[0]) if row is not None else 0
            except sqlite3.OperationalError:
                return None

    @_transient_safe(lambda: None)
    def group_regions(self, query: str = "", by: str = "name", limit: int = 200) -> dict | None:
        """Топ-N областей, сгруппированных по ``name`` либо ``category``.

        Зачем отдельный метод, а не срез выдачи: списочная ветка ``search_regions``
        при пустом query идёт ``ORDER BY r.name``, поэтому ``limit`` даёт АЛФАВИТНЫЙ
        префикс, а не выборку. Любая агрегация по такому срезу систематически неверна
        (на боевой конфигурации топ-10 по 5000 строкам из 57 652 не пересекался с
        истинным). Здесь считает SQLite по ПОЛНОМУ набору, а ``limit`` режет уже
        готовые группы.

        WHERE повторяет ``search_regions``/``count_regions`` слово в слово, поэтому
        сумма COUNT по ВСЕМ группам равна ``count_regions(query)``.

        Returns:
            ``{"groups": [{"key", "count"}], "groups_total": N}`` (группы отсортированы
            по убыванию count, при равенстве — по ключу), либо None если таблицы нет.
        """
        # v1.45.0 (Д17, Р3): у модуля без категории (уровня конфигурации, категории вне словаря) ключ —
        # первый сегмент пути: `Ext`/`Configuration` и файл в корне — 'Configuration', иначе сам сегмент
        # (тем же правилом, что `_group_key` хелпера). Строки по-прежнему несут category=None.
        seg = "substr(m.rel_path, 1, instr(m.rel_path, '/') - 1)"
        col = (
            f"COALESCE(m.category, CASE WHEN instr(m.rel_path, '/') = 0 THEN 'Configuration' "
            f"WHEN {seg} IN ('Ext', 'Configuration') THEN 'Configuration' ELSE {seg} END)"
            if by == "category"
            else "r.name"
        )
        with self._lock:
            try:
                where = ""
                params: tuple = ()
                if query and query.strip():
                    where = "WHERE py_lower(r.name) LIKE py_lower(?) ESCAPE '\\' "
                    params = (_like_contains(query.strip()),)
                rows = self._conn.execute(
                    f"SELECT {col} AS k, COUNT(*) AS c "
                    "FROM regions r JOIN modules m ON m.id = r.module_id "
                    f"{where}"
                    f"GROUP BY {col} ORDER BY c DESC, k LIMIT ?",
                    (*params, limit),
                ).fetchall()
                total_row = self._conn.execute(
                    "SELECT COUNT(*) FROM (SELECT 1 FROM regions r JOIN modules m ON m.id = r.module_id "
                    f"{where}"
                    f"GROUP BY {col})",
                    params,
                ).fetchone()
                return {
                    "groups": [{"key": r["k"], "count": int(r["c"])} for r in rows],
                    "groups_total": int(total_row[0]) if total_row is not None else 0,
                }
            except sqlite3.OperationalError:
                return None

    def _module_headers_counts(self, query: str) -> tuple[int, int]:
        """``(всего, с непустым текстом)`` шапок по ``query``. **INTERNAL, LOCKLESS** — вызывающий
        держит ``self._lock``. JOIN modules mirrors search_module_headers exactly (drops orphaned
        header rows so the count matches len(search_module_headers(q, huge)))."""
        select = (
            "SELECT COUNT(*), COALESCE(SUM(mh.header_comment <> ''), 0) "
            "FROM module_headers mh JOIN modules m ON m.id = mh.module_id"
        )
        if not query or not query.strip():
            row = self._conn.execute(select).fetchone()
        else:
            row = self._conn.execute(
                select + " WHERE py_lower(mh.header_comment) LIKE py_lower(?) ESCAPE '\\'",
                (_like_contains(query.strip()),),
            ).fetchone()
        return (int(row[0]), int(row[1])) if row is not None else (0, 0)

    @_transient_safe(lambda: None)
    def count_module_headers(self, query: str = "") -> int | None:
        """COUNT of module headers matching ``query`` (same WHERE as search_module_headers).

        Index-side total — does NOT include live extension rows. None if the
        ``module_headers`` table is missing.
        """
        with self._lock:
            try:
                return self._module_headers_counts(query)[0]
            except sqlite3.OperationalError:
                return None

    @_transient_safe(lambda: None)
    def count_module_headers_with_text(self, query: str = "") -> tuple[int, int] | None:
        """``(всего, с текстом)`` — ``count_module_headers`` плюс число строк с НЕПУСТОЙ шапкой (v17).

        С v17 модуль, у которого в начале только лицензия, хранит строку с пустым текстом: на пустом
        запросе она входит во «всего», но не в «с текстом» (на непустом запросе пустая шапка не
        совпадает, и числа равны). ``None`` — таблицы нет."""
        with self._lock:
            try:
                return self._module_headers_counts(query)
            except sqlite3.OperationalError:
                return None

    def _defined_type_members(self, name: str) -> list[str] | None:
        """Состав определяемого типа каноническими ссылками; ``None`` — раскрыть нечем.

        **INTERNAL, LOCKLESS: вызывающий ОБЯЗАН держать ``self._lock``.** Оба
        вызывающих (``get_event_subscriptions`` и ``get_event_subscriptions_exact``)
        передают этот метод классификатору ИЗ-ПОД своего ``with self._lock``, поэтому
        внутри идёт ``_find_defined_type_locked``, а не публичный
        ``find_defined_type``: тот берёт ТОТ ЖЕ ``threading.Lock`` (не ``RLock``), и
        повторный захват вешал бы поток НАВСЕГДА. Тот же контракт и та же причина,
        что у пары ``_resolve_target_key`` / ``resolve_target_identity``.

        Кеш на время жизни ридера: раскрытие набора ``DefinedType.X`` спрашивается
        по строке подписки, а подписок сотни — без кеша один запрос дал бы сотни
        одинаковых SELECT-ов.
        """
        key = name.lower()
        cached = self._defined_type_cache.get(key, _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        row = self._find_defined_type_locked(name)
        members = row.get("types") if row else None
        self._defined_type_cache[key] = members
        return members

    @_transient_safe(lambda: None)
    def get_event_subscriptions(
        self,
        object_name: str = "",
        custom_only: bool = False,
        event_filter: list[str] | str | None = None,
        object_ref: str = "",
        target_refs: tuple[str, ...] | list[str] | None = None,
    ) -> list[dict] | None:
        """Get event subscriptions from the index, optionally filtered.

        Args:
            object_name: Имя объекта БЕЗ префикса. Матчинг exact-с-фолбэком (v1.28.0):
                         точное совпадение по ИМЕННОЙ части типа-источника; подстрока —
                         только если точных нет (вход = фрагмент имени). Category-blind.
            custom_only: Not applied here (requires prefix detection from helpers).
            object_ref:  Canonical ref ("Document.X"). Если задан — сравнение идет по
                         canonicalize_type_ref, то есть category-AWARE, и partial-фолбэка
                         НЕТ (явный ref = точное намерение).
            event_filter: Фильтр по событию (case-insensitive substring). Применяется
                          ПОСЛЕ классификации exact/partial — иначе отсутствие события у
                          точного источника воскрешало бы подстрочного омонима. Допустима
                          одна строка — она оборачивается в список: без этого Python
                          итерирует строку по символам и каждый символ становится
                          substring-матчем.

        Returns:
            List of dicts matching find_event_subscriptions format, or None
            if the table is empty / missing. При непустом object_name/object_ref каждая
            строка несет ``scope``: "exact" | "partial" | "universal"; без фильтра объекта
            возвращается прежний компактный список (без scope и без source_types).
        """
        # Normalize a bare string to a one-element list (see docstring).
        if isinstance(event_filter, str):
            event_filter = [event_filter] if event_filter else None
        with self._lock:
            try:
                # NB: НЕТ WHERE по событию (v1.28.0). Фильтр уехал в Python и применяется
                # ПОСЛЕ классификации exact/partial — см. развёрнутый комментарий ниже.
                # Таблица мала (сотни строк), полное чтение дешево.
                rows = self._conn.execute(_ES_SELECT_SQL(self.has_declared_composition)).fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                # Таблица пуста/отсутствует → None (caller падает в live-фолбэк).
                # Случай «таблица непуста, а фильтр не совпал → [] (authoritative)»
                # теперь получается сам собой: rows непусты → возвращаем (возможно
                # пустой) отфильтрованный список.
                return None

            name_lower = object_name.lower() if object_name else ""
            ref_lower = object_ref.lower() if object_ref else ""
            entries: list[tuple[dict, list[str]]] = []

            for r in rows:
                source_types = _json_list(r["source_types"])
                source_type_sets = _row_type_sets(r)

                handler_module = r["handler_module"] or ""
                handler_procedure = r["handler_procedure"] or ""
                handler = f"CommonModule.{handler_module}.{handler_procedure}" if handler_module else handler_procedure

                entries.append(
                    (
                        {
                            "name": r["name"],
                            "synonym": r["synonym"] or "",
                            "source_types": source_types,
                            "source_type_sets": source_type_sets,
                            "source_count": r["source_count"] or 0,
                            "event": r["event"] or "",
                            "handler": handler,
                            "handler_module": handler_module,
                            "handler_procedure": handler_procedure,
                            "file": r["file"] or "",
                        },
                        source_types,
                    )
                )

            def _apply_event_filter(items: list[dict]) -> list[dict]:
                if not event_filter:
                    return items
                evs = [e.lower() for e in event_filter]
                return [s for s in items if any(ev in (s.get("event") or "").lower() for ev in evs)]

            if not name_lower and not ref_lower:
                compact = [
                    {k: v for k, v in e.items() if k not in ("source_types", "source_type_sets")} for e, _ in entries
                ]
                return _apply_event_filter(compact)

            # v1.28.0: EXACT-С-ФОЛБЭКОМ.
            # Раньше искомое имя сравнивалось с ПОЛНОЙ формой типа подстрокой
            # (`name in "CatalogObject.XПрисоединенныеФайлы"`), из-за чего полное имя
            # объекта цепляло более длинный омоним — ДРУГОЙ объект.
            #   1) сравниваем с ИМЕННОЙ частью типа (или canonical ref при object_ref);
            #   2) есть точные → отдаём только их (подстрочные не подмешиваем);
            #   3) точных нет → фолбэк на подстроку (вход был ФРАГМЕНТОМ имени).
            # ПОРЯДОК КРИТИЧЕН: классификация идёт по ПОЛНОМУ набору подписок, а
            # event_filter применяется ПОСЛЕ. Если фильтровать по событию в SQL (как было),
            # точная подписка без нужного события выпадает ДО классификации, exact-набор
            # пустеет и partial-фолбэк воскрешает омонима.
            # Universal (пустой source_types) — catch-all, включается ВСЕГДА.
            #
            # v16: между exact и partial встала группа ``set`` — подписка на НАБОР
            # типов. Она НЕ универсальна (типизирована, просто набором), включается
            # ВСЕГДА, как universal, и наличием exact не подавляется: набор — это
            # доказанное типовое совпадение, а не нечёткое. ``universal`` теперь
            # означает ДЕЙСТВИТЕЛЬНО пустой источник — ни типов, ни наборов.
            refs = list(target_refs or ()) or ([object_ref] if object_ref else [])
            exact_hits: list[dict] = []
            set_hits: list[dict] = []
            partial_hits: list[dict] = []
            universal: list[dict] = []

            for entry, _types in entries:
                verdict = classify_subscription_row(
                    entry["source_types"],
                    entry["source_type_sets"],
                    object_name=object_name,
                    object_ref=object_ref,
                    target_refs=refs,
                    defined_type_members=self._defined_type_members,
                )
                if verdict is None:
                    continue
                scope, matched_via, matched_types, matched_sets = verdict
                row = {
                    **entry,
                    "scope": scope,
                    "matched_via": matched_via,
                    "matched_types": matched_types,
                    "matched_sets": matched_sets,
                }
                if scope == "universal":
                    universal.append(row)
                elif scope == "exact":
                    exact_hits.append(row)
                elif scope == "set":
                    set_hits.append(row)
                else:
                    partial_hits.append(row)

            matched = exact_hits if exact_hits else partial_hits
            return _apply_event_filter(matched + set_hits + universal)

    @_transient_safe(lambda: None)
    def get_event_subscriptions_exact(self, object_ref: str) -> list[dict] | None:
        """Event subscriptions whose source canonicalizes to an EXACT object ref.

        ``source_types`` stores type-FORMS (``DocumentObject.X``, ``DocumentRef.X``,
        ``CatalogManager.X`` …). Each element is normalized via ``canonicalize_type_ref``
        → ``Document.X`` and compared to ``object_ref`` exactly, so ``Document.X`` will
        NOT pull in ``Document.XYZ`` (the substring trap of ``get_event_subscriptions``).
        Subscriptions with an EMPTY ``source_types`` are **universal** catch-alls (they
        fire for any source) and are included too — ``scope`` marks each row ``"exact"``
        or ``"universal"``, and the list is sorted exact-first (v1.28.0, #2). Read-only;
        no schema/builder bump.

        Args:
            object_ref: canonical English ``Type.Name`` ref.

        Returns:
            ``list[dict]`` (``find_event_subscriptions`` shape, with ``source_types`` and
            a ``scope`` field) of subscriptions whose source is exactly this object OR
            universal, or ``None`` if the table is empty/missing. ``[]`` when present but
            nothing matches (and no universal subscriptions exist).
        """
        with self._lock:
            try:
                rows = self._conn.execute(_ES_SELECT_SQL(self.has_declared_composition)).fetchall()
            except sqlite3.OperationalError:
                return None
            if not rows:
                return None
            result: list[dict] = []
            for r in rows:
                source_types = _json_list(r["source_types"])
                source_type_sets = _row_type_sets(r)
                # #2 (v1.28.0): a subscription with EMPTY source_types is a *universal*
                # catch-all — it fires for ANY source, so it applies to this object too.
                # Silently dropping it (the old ``if not any(...)``) undercounted the
                # section vs ``find_event_subscriptions`` (on configs with many shared
                # catch-all subscriptions the count was off by a large factor).
                # A NON-empty source_types still needs an EXACT canonical match (no
                # substring re-introduction); ``scope`` marks the two apart for the caller.
                #
                # v16: это ТРЕТИЙ матчер подписок, и он обязан классифицировать так же,
                # как два остальных, — иначе сводка секции `roles`/`subscriptions`
                # профиля разойдётся с `find_event_subscriptions` на одних и тех же
                # строках. Классификатор один на всех.
                verdict = classify_subscription_row(
                    source_types,
                    source_type_sets,
                    object_ref=object_ref,
                    target_refs=(object_ref,),
                    defined_type_members=self._defined_type_members,
                )
                if verdict is None or verdict[0] == "partial":
                    # partial здесь недостижим (вход типизированный), но отбрасываем
                    # явно: контракт метода — «ТОЧНО этот объект либо universal».
                    continue
                scope, matched_via, matched_types, matched_sets = verdict
                handler_module = r["handler_module"] or ""
                handler_procedure = r["handler_procedure"] or ""
                handler = f"CommonModule.{handler_module}.{handler_procedure}" if handler_module else handler_procedure
                result.append(
                    {
                        "name": r["name"],
                        "synonym": r["synonym"] or "",
                        "source_types": source_types,
                        "source_type_sets": source_type_sets,
                        "source_count": r["source_count"] or 0,
                        "event": r["event"] or "",
                        "handler": handler,
                        "handler_module": handler_module,
                        "handler_procedure": handler_procedure,
                        "scope": scope,
                        "matched_via": matched_via,
                        "matched_types": matched_types,
                        "matched_sets": matched_sets,
                        "file": r["file"] or "",
                    }
                )
            # Stable: exact before set before universal so a limited preview always shows
            # the explicit-source subscriptions first (universal is the long catch-all tail).
            _order = {"exact": 0, "set": 1, "universal": 2}
            result.sort(key=lambda d: _order.get(d["scope"], 3))
            return result

    @_transient_safe(lambda: None)
    def get_scheduled_jobs(self, name: str = "") -> list[dict] | None:
        """Get scheduled jobs from the index, optionally filtered by name.

        Returns:
            List of dicts matching find_scheduled_jobs format, or None
            if the table is empty / missing.
        """
        with self._lock:
            try:
                sql = (
                    "SELECT name, synonym, method_name, handler_module, "
                    "handler_procedure, use, predefined, restart_count, "
                    "restart_interval, file FROM scheduled_jobs"
                )
                params: tuple = ()
                if name:
                    sql += " WHERE py_lower(name) LIKE py_lower(?) ESCAPE '\\'"
                    params = (_like_contains(name),)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                return [] if name else None

            return [
                {
                    "name": r["name"],
                    "synonym": r["synonym"] or "",
                    "method_name": r["method_name"] or "",
                    "handler_module": r["handler_module"] or "",
                    "handler_procedure": r["handler_procedure"] or "",
                    "use": bool(r["use"]),
                    "predefined": bool(r["predefined"]),
                    "restart_on_failure": {
                        "count": r["restart_count"] or 0,
                        "interval": r["restart_interval"] or 0,
                    },
                    "file": r["file"] or "",
                }
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def get_functional_options(self, object_name: str = "") -> list[dict] | None:
        """Get functional options from the index, optionally filtered.

        Args:
            object_name: Filter by content list (case-insensitive substring).

        Returns:
            List of dicts matching find_functional_options format, or None
            if the table is empty / missing.
        """
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT name, synonym, location, content, file FROM functional_options"
                ).fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                return None

            result: list[dict] = []
            name_lower = object_name.lower() if object_name else ""

            for r in rows:
                content_list: list[str] = []
                try:
                    content_list = json.loads(r["content"]) if r["content"] else []
                except (ValueError, TypeError):
                    pass

                entry = {
                    "name": r["name"],
                    "synonym": r["synonym"] or "",
                    "location": r["location"] or "",
                    "content": content_list,
                    "file": r["file"] or "",
                }

                if name_lower:
                    if any(name_lower in c.lower() for c in content_list):
                        result.append(entry)
                else:
                    result.append(entry)

            return result

    @_transient_safe(lambda: None)
    def get_functional_options_exact(self, object_ref: str, include_members: bool = True) -> list[dict] | None:
        """Functional options whose content references an EXACT object ref.

        ``content`` stores canonical English refs (``Document.X`` and attribute-scoped
        ``Document.X.TabularSection.Y.Attribute.Z``). Matches ``object_ref`` exactly,
        plus — when *include_members* — content starting with ``<ref>.``. Avoids the
        substring false-positive of ``get_functional_options``. Read-only; no bump.

        Args:
            object_ref: canonical English ``Type.Name`` ref.
            include_members: include attribute/TS-scoped content (default ``True`` — an
                FO scoping a single attribute still "affects" the object).

        Returns:
            ``list[dict]`` (``find_functional_options`` shape) or ``None`` if the table
            is empty/missing. ``[]`` when present but nothing matches.
        """
        ref_lower = object_ref.lower()
        member_prefix = ref_lower + "."
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT name, synonym, location, content, file FROM functional_options"
                ).fetchall()
            except sqlite3.OperationalError:
                return None
            if not rows:
                return None
            result: list[dict] = []
            for r in rows:
                content_list: list[str] = []
                try:
                    content_list = json.loads(r["content"]) if r["content"] else []
                except (ValueError, TypeError):
                    pass
                matched = False
                for c in content_list:
                    cl = (c or "").lower()
                    if cl == ref_lower or (include_members and cl.startswith(member_prefix)):
                        matched = True
                        break
                if not matched:
                    continue
                result.append(
                    {
                        "name": r["name"],
                        "synonym": r["synonym"] or "",
                        "location": r["location"] or "",
                        "content": content_list,
                        "file": r["file"] or "",
                    }
                )
            return result

    @_transient_safe(lambda: None)
    def get_subsystems_for_object(self, object_name: str) -> list[dict] | None:
        """Find subsystems containing a given object.

        Args:
            object_name: Object name (case-insensitive substring match against object_ref).

        Returns:
            List of dicts {name, synonym, file, files, matched_refs} or None if table
            missing. ``files`` (v1.37.0) is the ADDITIVE full, sorted, de-duplicated
            list of the files that declared the subsystem; ``file`` stays a string.

        v1.37.0 — три правки, все аддитивные по форме:

        * ``file`` и ``synonym`` берутся из ОДНОЙ строки — первой после сортировки
          по нормализованному пути. Прежде группировка перезаписывала оба поля
          ПОСЛЕДНЕЙ строкой группы при ``SELECT`` без ``ORDER BY``, и
          ``Subsystems/Продажи.xml`` с синонимом A вместе с
          ``Subsystems/Продажи/Ext/Subsystem.xml`` с синонимом B могли дать `file`
          первого и `synonym` второго — комбинацию, которой нет ни в одном исходнике.
        * ``matched_refs`` НЕ дедуплицируется: коллектор допускает строки из каждого
          найденного файла, и один и тот же ``Document.Заказ`` в двух XML даёт две
          записи. Дедуп сменил бы КРАТНОСТЬ у внешнего потребителя, который их
          считает. Добавлен только детерминированный порядок.
        * Широкий ``except sqlite3.OperationalError: return None`` убран — он глушил
          не-транзиентные ошибки, которые ``@_transient_safe`` обязан пере-бросить.
          Контракт докстринга «``None`` if table missing» сохраняется сам собой:
          ``"no such table"`` входит в ``_TRANSIENT_SQLITE_MARKERS``, то есть
          декоратор отдаёт тот же ``None``. Меняется ровно одно: ``"no such column"``
          / ``"malformed"`` / ``"disk I/O error"`` перестают выдаваться за «таблицы нет».
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT subsystem_name, subsystem_synonym, object_ref, file "
                "FROM subsystem_content WHERE py_lower(object_ref) LIKE py_lower(?) ESCAPE '\\'",
                (_like_contains(object_name),),
            ).fetchall()

            if not rows:
                return []  # Table exists but no matches — don't fallback

            def _norm(path) -> str:
                return str(path or "").replace("\\", "/")

            grouped: dict[str, dict] = {}
            for r in rows:
                key = r["subsystem_name"]
                slot = grouped.get(key)
                if slot is None:
                    slot = grouped[key] = {"files": set(), "rows": [], "refs": []}
                file_norm = _norm(r["file"])
                if file_norm:
                    slot["files"].add(file_norm)
                # Пара (file, synonym) хранится ЦЕЛИКОМ, чтобы победитель отдал оба
                # поля из одной и той же строки.
                slot["rows"].append((file_norm, r["subsystem_synonym"] or ""))
                slot["refs"].append((_norm(r["object_ref"]).lower(), _norm(r["file"]), r["object_ref"]))

            result = []
            for name in sorted(grouped, key=lambda n: (str(n or "").lower(), str(n or ""))):
                info = grouped[name]
                winner = min(info["rows"], key=lambda pair: (pair[0], pair[1]))
                result.append(
                    {
                        "name": name,
                        "synonym": winner[1],
                        "file": winner[0],
                        "files": sorted(info["files"]),
                        "matched_refs": [raw for _k, _f, raw in sorted(info["refs"])],
                    }
                )
            return result

    @_transient_safe(lambda: None)
    def get_subsystem_lookup(self, query: str) -> dict | None:
        """ОБА вопроса за ОДИН полный проход по ``subsystem_content`` плюс
        кандидаты пустых подсистем из существующих каталогов.

        * ``direct`` — «состав подсистемы X»: ``subsystem_name`` равен запросу;
          точный ``subsystem_synonym`` сохраняется только для файла, basename
          которого уже был достижим прежним query-bearing live-glob;
        * ``containing`` — «в какие подсистемы входит объект X»: хотя бы один
          ``object_ref`` СОДЕРЖИТ запрос (подстрока — зеркало ``LIKE %q%`` из
          ``get_subsystems_for_object``); подсистемы из ``direct`` не дублируются.

        До v1.36.0 второй вопрос выдавался за первый: состав подменялся списком
        ссылок, ТЕКСТ которых содержал имя подсистемы (на боевой конфигурации —
        4 элемента вместо 124).

        Нормализация — ``str.lower()``, буквально как у UDF ``py_lower``, а не
        ``casefold``: два нормализатора одного проекта не должны расходиться на
        экзотических символах.

        Почему полный проход, а не индексный ``COLLATE NOCASE``: тот складывает
        регистр только для ASCII, и при ``Почта`` (файл A) и ``почта`` (файл B)
        вернул бы ОДНУ строку, выдав её за все. Цена — 26-39 мс на ЕРП-масштабе
        (33-40 K строк), платится ОДИН раз на вызов ``analyze_subsystem``: обе
        группы и весь сохранённый в таблице состав собираются этим же проходом,
        второго запроса нет. ``has_metadata`` означает включённую build-опцию, а
        не успешный parse каждого metadata-файла; поэтому полнота здесь
        относится к строкам ``subsystem_content``, а не служит сертификатом
        всего current-root.

        Порядок ``content`` — порядок вставки (``id``) = порядок ``<Content>`` в
        XML; он наблюдаем и закреплён ``ORDER BY id``.

        Три таблицы читаются ТРЕМЯ операторами, то есть тремя неявными
        транзакциями: in-place пересборка (``_begin_inplace_rebuild``) СОХРАНЯЕТ
        ``has_metadata``, но опустошает таблицы, и её окно видно читателю. Поэтому
        чтение обрамлено снимком ``(build_in_progress, PRAGMA data_version)`` до и
        после: выставленный маркер либо смена поколения дают ``None``, а не
        частичный состав, выданный за полный.

        Returns:
            ``{"direct": [...], "containing": [...], "direct_candidates": [...],
            "synonym_candidates_supported": bool}``; ``None`` — нужных таблиц нет /
            идёт пересборка / поколение сменилось между чтениями / транзиентный
            сбой. Пустые группы окончательны в домене успешно
            индексированных metadata-строк только когда одновременно пуст
            ``direct_candidates`` и ``synonym_candidates_supported=True``; malformed
            XML build штатно пропускает, и этот метод не выдаёт его отсутствие за
            доказательство полноты всего корня.
        """
        q = (query or "").lower()

        def _generation() -> tuple:
            """Маркер незавершённой in-place пересборки + поколение данных.

            Зовётся ТОЛЬКО под уже взятым ``self._lock`` (он не реентерабельный).
            ``PRAGMA data_version`` меняется, когда ЧУЖОЕ соединение закоммитило, —
            тем же способом, что и ``get_build_capabilities``.
            """
            marker_row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'build_in_progress'").fetchone()
            version_row = self._conn.execute("PRAGMA data_version").fetchone()
            return (
                marker_row["value"] if marker_row is not None else None,
                version_row[0] if version_row is not None else None,
            )

        def _legacy_synonym_candidate(file: str) -> bool:
            """Не превращать сохранение старого synonym-match в новый глобальный поиск."""
            basename = (file or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
            return bool(q) and q in basename

        grouped: dict[tuple[str, str], dict] = {}
        with self._lock:
            generation_pre = _generation()
            if generation_pre[0] not in (None, "0"):
                # Идёт in-place пересборка: `has_metadata` уже переписан НАМЕРЕНИЕМ
                # новой сборки, а таблицы пусты либо заполняются. Строгое `== "1"`
                # не используется намеренно: здесь безопасная сторона — уйти в live
                # на ЛЮБОМ нераспознанном значении маркера, а не опубликовать состав.
                return None
            feature_rows = self._conn.execute(
                "SELECT key, value FROM index_meta WHERE key IN ('has_metadata', 'has_synonyms')"
            ).fetchall()
            features = {r["key"]: str(r["value"]) == "1" for r in feature_rows}
            # Таблица физически есть и при build_metadata=False, но пустой ответ
            # тогда не является обратным поиском. None переводит helper в честную
            # live-ветку. С v1.38.0 она отвечает и на ОБРАТНЫЙ вопрос
            # (`match='content'` через подстрочный префильтр), поэтому флаг
            # `reverse_lookup_supported` на ней True, а неполноту прохода называет
            # `_meta.live_scan.truncated`.
            #
            # Дефолты РАЗНЫЕ намеренно. `has_metadata` при отсутствии ключа —
            # False, как у `get_build_capabilities`: безопасная сторона здесь —
            # уйти в live, а не объявить пустые группы окончательными.
            # `has_synonyms` — True, как у легаси-ветки: там отсутствие ключа
            # исторически означает «синонимы есть». Новый v15 build пишет оба
            # ключа; старый индекс server может ОТКРЫТЬ до явного
            # `rlm_index update`, поэтому defaults — реальный compatibility-путь.
            if not features.get("has_metadata", False):
                return None
            synonyms_supported = features.get("has_synonyms", True)
            if not q:
                return {
                    "direct": [],
                    "containing": [],
                    "direct_candidates": [],
                    "synonym_candidates_supported": synonyms_supported,
                }
            rows = self._conn.execute(
                "SELECT subsystem_name, subsystem_synonym, object_ref, file FROM subsystem_content ORDER BY id"
            ).fetchall()
            # subsystem_content не представляет пустой <Content>. Используем
            # существующие каталоги только как список кандидатов; содержимое XML
            # и точный Name либо legacy-достижимый Synonym повторно проверит helper.
            # ТРИ раскладки: CF-sibling кладёт XML НЕПОСРЕДСТВЕННО в `Subsystems`,
            # EDT — в собственный подкаталог (`Subsystems/<Имя>/<Имя>.mdo`),
            # CF-Ext — в `Subsystems/<Имя>/Ext/<любой>.xml`. Отбор делает Python
            # ниже; SQL лишь сужает до поддерева `Subsystems` любой глубины.
            path_rows = self._conn.execute(
                "SELECT rel_path, filename FROM file_paths "
                "WHERE extension IN ('.xml', '.mdo') "
                "AND (rel_path LIKE 'Subsystems/%' OR rel_path LIKE '%/Subsystems/%')"
            ).fetchall()
            synonym_rows = self._conn.execute(
                "SELECT object_name, synonym, file FROM object_synonyms WHERE category='Subsystems'"
            ).fetchall()
            if _generation() != generation_pre:
                # Между тремя чтениями чужое соединение закоммитило (началась либо
                # завершилась пересборка). Три набора строк могут относиться к
                # РАЗНЫМ поколениям — склеивать их в один «состав» нельзя.
                return None
        for r in rows:
            key = (r["subsystem_name"], r["file"] or "")
            entry = grouped.get(key)
            if entry is None:
                name_l = (r["subsystem_name"] or "").lower()
                syn_l = (r["subsystem_synonym"] or "").lower()
                entry = {
                    "name": r["subsystem_name"],
                    "synonym": r["subsystem_synonym"] or "",
                    "file": r["file"] or "",
                    "content": [],
                    "matched_by": (
                        "name"
                        if name_l == q
                        else "synonym"
                        if syn_l == q and _legacy_synonym_candidate(r["file"])
                        else None
                    ),
                    "matched_refs": [],
                }
                grouped[key] = entry
            ref = r["object_ref"]
            entry["content"].append(ref)
            if q in (ref or "").lower():
                entry["matched_refs"].append(ref)
        direct, containing = [], []
        for e in grouped.values():
            if e["matched_by"] is not None:
                e.pop("matched_refs")
                direct.append(e)
            elif e["matched_refs"]:
                e.pop("matched_by")
                containing.append(e)

        # Каталог нужен только для строк, которых subsystem_content не может
        # представить (пустой <Content>). `_collect_subsystems_recursive` знает
        # три раскладки, и reader обязан дать кандидата для каждой:
        #   1. CF-sibling  `Subsystems/<Имя>.xml`;
        #   2. EDT         `Subsystems/<Имя>/<Имя>.mdo`;
        #   3. CF-Ext      `Subsystems/<Имя>/Ext/<любой>.xml`.
        # Это current-root lookup, НЕ merge nearby CFE.
        known = {(e["name"], e["file"]) for e in direct}
        candidates: set[str] = set()
        for r in path_rows:
            rel = (r["rel_path"] or "").replace("\\", "/")
            parts = rel.split("/")
            stem = Path(r["filename"] or "").stem
            is_cf_sibling = len(parts) >= 2 and parts[-2] == "Subsystems"
            is_edt = (
                len(parts) >= 3 and parts[-3] == "Subsystems" and parts[-2] == stem and rel.lower().endswith(".mdo")
            )
            is_cf_ext = (
                len(parts) >= 4 and parts[-4] == "Subsystems" and parts[-2] == "Ext" and rel.lower().endswith(".xml")
            )
            candidate_name = parts[-3] if is_cf_ext else stem
            if (
                (is_cf_sibling or is_edt or is_cf_ext)
                and candidate_name.lower() == q
                and (candidate_name, rel) not in known
            ):
                candidates.add(rel)

        # object_synonyms строится из `_iter_metadata_xml_files`, которая знает ВСЕ
        # раскладки, — поэтому здесь матчим ИМЯ как второй, независимый от раскладки
        # источник. Синоним матчим только на прежнем basename-кандидате: иначе
        # read-time bugfix незаметно становится новым глобальным synonym-search.
        # Одного его мало: до v1.47.0 строка появлялась ТОЛЬКО при НЕПУСТОМ <Synonym>, и на
        # подсистеме без синонима второй источник молчал (с v1.47.0 у неё строка с пустым синонимом).
        for r in synonym_rows:
            raw = strip_category_prefix("Subsystems", r["synonym"] or "")
            obj = r["object_name"] or ""
            key = (obj, r["file"] or "")
            synonym_hit = raw.lower() == q and _legacy_synonym_candidate(key[1])
            if (synonym_hit or obj.lower() == q) and key not in known:
                candidates.add(key[1])

        return {
            "direct": direct,
            "containing": containing,
            "direct_candidates": sorted(p for p in candidates if p),
            # build_synonyms=False делает каталог полным по имени, но не по
            # синониму; helper в этом редком режиме обязан сохранить live fallback.
            "synonym_candidates_supported": synonyms_supported,
        }

    @_transient_safe(lambda: None)
    def get_http_services(self, name: str = "") -> list[dict] | None:
        """Get HTTP services from the index, optionally filtered by name."""
        with self._lock:
            try:
                sql = "SELECT name, root_url, templates_json, file FROM http_services"
                params: tuple = ()
                if name:
                    sql += " WHERE py_lower(name) LIKE py_lower(?) ESCAPE '\\'"
                    params = (_like_contains(name),)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                return [] if name else None

            return [
                {
                    "name": r["name"],
                    "root_url": r["root_url"],
                    "templates": json.loads(r["templates_json"]),
                    "file": r["file"],
                }
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def get_web_services(self, name: str = "") -> list[dict] | None:
        """Get web services from the index, optionally filtered by name."""
        with self._lock:
            try:
                sql = "SELECT name, namespace, operations_json, file FROM web_services"
                params: tuple = ()
                if name:
                    sql += " WHERE py_lower(name) LIKE py_lower(?) ESCAPE '\\'"
                    params = (_like_contains(name),)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                return [] if name else None

            return [
                {
                    "name": r["name"],
                    "namespace": r["namespace"],
                    "operations": json.loads(r["operations_json"]),
                    "file": r["file"],
                }
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def get_xdto_packages(self, name: str = "") -> list[dict] | None:
        """Get XDTO packages from the index, optionally filtered by name."""
        with self._lock:
            try:
                sql = "SELECT name, namespace, types_json, file FROM xdto_packages"
                params: tuple = ()
                if name:
                    sql += " WHERE py_lower(name) LIKE py_lower(?) ESCAPE '\\'"
                    params = (_like_contains(name),)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None

            if not rows:
                return [] if name else None

            return [
                {
                    "name": r["name"],
                    "namespace": r["namespace"],
                    "types": json.loads(r["types_json"]),
                    "file": r["file"],
                }
                for r in rows
            ]

    # --- Level-8: extension overrides ---

    @_transient_safe(lambda: None)
    def get_extension_overrides(
        self,
        object_name: str = "",
        method_name: str = "",
    ) -> list[dict] | None:
        """Query extension overrides with optional filters.

        Returns None if the table doesn't exist (pre-v9 index).
        """
        with self._lock:
            try:
                rows = self._conn.execute("SELECT * FROM extension_overrides").fetchall()
                result = [dict(r) for r in rows]
                # Python-side case-insensitive filter (COLLATE NOCASE doesn't work for Cyrillic)
                if object_name:
                    obj_lower = object_name.lower()
                    result = [r for r in result if r.get("object_name", "").lower() == obj_lower]
                if method_name:
                    meth_lower = method_name.lower()
                    result = [r for r in result if r.get("target_method", "").lower() == meth_lower]
                return result
            except sqlite3.OperationalError:
                return None

    @_transient_safe(lambda: None)
    def count_overrides_by_extension_root(self) -> dict[str, int] | None:
        """COUNT перехватов по корню расширения (index-side, дёшево).

        Возвращает {extension_root: count}. None если таблицы нет (pre-v9 индекс).
        Ключ — extension_root в той форме, как сохранил builder (ext.path /
        current.path); потребитель нормализует пути на своей стороне.
        """
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT extension_root, COUNT(*) AS n FROM extension_overrides GROUP BY extension_root"
                ).fetchall()
                return {r["extension_root"]: int(r["n"]) for r in rows}
            except sqlite3.OperationalError:
                return None

    @_transient_safe(dict)
    def get_overrides_for_path(self, rel_path: str) -> dict[str, list[dict]]:
        """Get all overrides for a module by source_path, grouped by target_method.

        Returns empty dict if table doesn't exist or no overrides found.
        """
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT * FROM extension_overrides WHERE source_path = ?",
                    (rel_path,),
                ).fetchall()
            except sqlite3.OperationalError:
                return {}
            result: dict[str, list[dict]] = {}
            for r in rows:
                d = dict(r)
                method = d.get("target_method", "")
                result.setdefault(method, []).append(d)
            return result

    def get_extension_overrides_grouped(
        self,
        base_path: str = "",
    ) -> dict[str, list[dict]] | None:
        """Get all overrides grouped by extension_root.

        For extension configs: if extension_root == base_path, key is "self".
        Returns None if table doesn't exist.
        """
        with self._lock:
            try:
                rows = self._conn.execute("SELECT * FROM extension_overrides").fetchall()
            except sqlite3.OperationalError:
                return None

            # Determine config role
            config_role = ""
            try:
                meta_row = self._conn.execute("SELECT value FROM index_meta WHERE key = 'config_role'").fetchone()
                if meta_row:
                    config_role = meta_row["value"]
            except sqlite3.Error:
                pass

            result: dict[str, list[dict]] = {}
            for r in rows:
                d = dict(r)
                ext_root = d.get("extension_root", "")
                if config_role == "extension" and base_path and ext_root == base_path:
                    key = "self"
                else:
                    key = ext_root
                result.setdefault(key, []).append(d)
            return result

    @_transient_safe(lambda: None)
    def get_form_elements(
        self,
        object_name: str = "",
        form_name: str = "",
        handler: str = "",
    ) -> list[dict] | None:
        """Get form elements (handlers, commands, attributes) as raw rows.

        Returns None if table doesn't exist (pre-v10 index).
        """
        with self._lock:
            try:
                conditions: list[str] = []
                params: list[str] = []
                if object_name:
                    conditions.append("object_name = ?")
                    params.append(object_name)
                if form_name:
                    conditions.append("form_name = ?")
                    params.append(form_name)
                if handler:
                    conditions.append("handler = ? COLLATE NOCASE")
                    params.append(handler)

                where = " WHERE " + " AND ".join(conditions) if conditions else ""
                rows = self._conn.execute(
                    f"SELECT * FROM form_elements{where}",  # noqa: S608
                    params,
                ).fetchall()
                return [dict(r) for r in rows]
            except sqlite3.OperationalError:
                return None

    @_transient_safe(lambda: None)
    def get_object_attributes(
        self,
        attr_name: str = "",
        object_name: str = "",
        category: str = "",
        kind: str = "",
        limit: int = 500,
    ) -> list[dict] | None:
        """Search indexed object attributes by name, object, category, or kind.

        ``attr_name`` — подстрока имени/синонима реквизита; ``object_name`` — ТОЧНОЕ
        регистронезависимое имя объекта (v1.40.0; было подстрокой).

        Returns list of dicts or None if table missing (fallback allowed).
        """
        with self._lock:
            try:
                conditions: list[str] = []
                params: list[str | int] = []
                if attr_name:
                    conditions.append(
                        "(py_lower(attr_name) LIKE py_lower(?) ESCAPE '\\'"
                        " OR py_lower(attr_synonym) LIKE py_lower(?) ESCAPE '\\')"
                    )
                    params.extend([_like_contains(attr_name)] * 2)
                if object_name:
                    # v1.40.0: ТОЧНОЕ имя (регистронезависимо). Подстрока подмешивала
                    # соседа той же категории (ВзаиморасчетыССотрудниками +
                    # БухгалтерскиеВзаиморасчеты…) даже в get_object_full_structure,
                    # а живая ветка find_attributes всегда была точной.
                    conditions.append("py_lower(object_name) = py_lower(?)")
                    params.append(object_name)
                if category:
                    conditions.append("category = ?")
                    params.append(category)
                if kind:
                    conditions.append("attr_kind = ?")
                    params.append(kind.lower())

                where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
                sql = f"SELECT * FROM object_attributes{where} LIMIT ?"  # noqa: S608
                params.append(limit)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None

            results = []
            for r in rows:
                attr_type: list[str] = []
                try:
                    attr_type = json.loads(r["attr_type"]) if r["attr_type"] else []
                except (ValueError, TypeError):
                    pass
                results.append(
                    {
                        "object_name": r["object_name"],
                        "category": r["category"],
                        "attr_name": r["attr_name"],
                        "attr_synonym": r["attr_synonym"] or "",
                        "attr_type": attr_type,
                        "attr_kind": r["attr_kind"],
                        "ts_name": r["ts_name"],
                        "source_file": r["source_file"],
                    }
                )
            return results

    # v1.49.0 (Д9): `used_in` реквизита по `attr_kind` — те же суффиксы, что у строки `attribute_type` того же реквизита.
    _CHARACTERISTIC_ATTR_SUFFIX = {
        "attribute": "Attribute.{name}",
        "dimension": "Dimension.{name}",
        "resource": "Resource.{name}",
        "addressing_attribute": "AddressingAttribute.{name}",
        "ts_attribute": "TabularSection.{ts}.Attribute.{name}",
    }

    @_transient_safe(lambda: None)
    def find_characteristic_value_refs(self, pvh_name: str) -> list[dict] | None:
        """v1.49.0 (Д9, П5): реквизиты типа «значения характеристик ПВХ» — токен ``Characteristic.<ПВХ>`` в типе. Общий
        канонизатор строк ссылки токен отбрасывает (строки сборщика на ПВХ протекли бы в состав определяемых типов и
        подписок), поэтому строки раскрываются на чтении: ``{used_in, path, line: None, kind}``,
        ``kind='characteristic_value_type'``. Источники: реквизиты объектов (``object_attributes``; ``used_in`` — как у
        ``attribute_type`` того же реквизита, ``path`` — описатель) и верхние реквизиты форм (``form_elements``,
        ``kind='attribute'``; ``<Голова>.<Объект>.Form.<Ф>.Attribute.<Р>.Type``, у общей формы — ``CommonForm.<Ф>.…``,
        ``path`` — файл формы). Имя ПВХ — без учёта регистра (префильтр ``py_lower`` по подстроке, затем точный токен);
        порядок — ``(path, used_in)``. Таблиц нет — ``None``."""
        token = f"characteristic.{pvh_name}".casefold()
        pattern = _like_contains(f"Characteristic.{pvh_name}")
        with self._lock:
            try:
                attr_rows = self._conn.execute(
                    "SELECT object_name, category, attr_name, attr_type, attr_kind, ts_name, source_file "
                    "FROM object_attributes WHERE py_lower(attr_type) LIKE py_lower(?) ESCAPE '\\'",
                    (pattern,),
                ).fetchall()
                form_rows = self._conn.execute(
                    "SELECT object_name, category, form_name, element_name, element_type, file FROM form_elements "
                    "WHERE kind = 'attribute' AND py_lower(element_type) LIKE py_lower(?) ESCAPE '\\'",
                    (pattern,),
                ).fetchall()
            except sqlite3.OperationalError:
                return None
        out: list[dict] = []
        for r in attr_rows:
            try:
                types = json.loads(r["attr_type"]) if r["attr_type"] else []
            except (ValueError, TypeError):
                continue
            suffix = self._CHARACTERISTIC_ATTR_SUFFIX.get(r["attr_kind"])
            if suffix is None or not any(isinstance(t, str) and t.casefold() == token for t in types):
                continue
            head = _CATEGORY_TO_TYPE_PREFIX.get(r["category"], r["category"])
            member = suffix.format(name=r["attr_name"], ts=r["ts_name"] or "")
            out.append(
                {
                    "used_in": f"{head}.{r['object_name']}.{member}.Type",
                    "path": r["source_file"],
                    "line": None,
                    "kind": "characteristic_value_type",
                }
            )
        for r in form_rows:
            tails = [part.strip().rsplit(":", 1)[-1] for part in (r["element_type"] or "").split(",")]
            if not any(tail.casefold() == token for tail in tails):
                continue
            form_root = (
                f"CommonForm.{r['form_name']}"
                if r["category"] == "CommonForms"
                else f"{_CATEGORY_TO_TYPE_PREFIX.get(r['category'], r['category'])}.{r['object_name']}.Form.{r['form_name']}"
            )
            out.append(
                {
                    "used_in": f"{form_root}.Attribute.{r['element_name']}.Type",
                    "path": r["file"],
                    "line": None,
                    "kind": "characteristic_value_type",
                }
            )
        out.sort(key=lambda row: (row["path"], row["used_in"]))
        return out

    @_transient_safe(lambda: None)
    def get_predefined_items(
        self,
        item_name: str = "",
        object_name: str = "",
        limit: int = 500,
    ) -> list[dict] | None:
        """Search indexed predefined items by name or parent object.

        ``item_name`` — подстрока имени/синонима элемента; ``object_name`` — ТОЧНОЕ
        регистронезависимое имя объекта (v1.40.0; было подстрокой).

        Returns list of dicts or None if table missing (fallback allowed).
        """
        with self._lock:
            try:
                conditions: list[str] = []
                params: list[str | int] = []
                if item_name:
                    conditions.append(
                        "(py_lower(item_name) LIKE py_lower(?) ESCAPE '\\'"
                        " OR py_lower(item_synonym) LIKE py_lower(?) ESCAPE '\\')"
                    )
                    params.extend([_like_contains(item_name)] * 2)
                if object_name:
                    # v1.40.0: ТОЧНОЕ имя (регистронезависимо) — то же правило, что у
                    # get_object_attributes: подстрока подмешивала чужие объекты.
                    conditions.append("py_lower(object_name) = py_lower(?)")
                    params.append(object_name)

                where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
                sql = f"SELECT * FROM predefined_items{where} LIMIT ?"  # noqa: S608
                params.append(limit)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None

            results = []
            for r in rows:
                types: list[str] = []
                try:
                    types = json.loads(r["types_json"]) if r["types_json"] else []
                except (ValueError, TypeError):
                    pass
                results.append(
                    {
                        "object_name": r["object_name"],
                        "category": r["category"],
                        "item_name": r["item_name"],
                        "item_synonym": r["item_synonym"] or "",
                        "item_code": r["item_code"] or "",
                        "types": types,
                        "is_folder": bool(r["is_folder"]),
                        "source_file": r["source_file"],
                    }
                )
            return results

    # Priority for ORDER BY. Lower number = higher priority = surfaced first when results are truncated.
    # v1.47.0: ЕДИНСТВЕННАЯ карта приоритетов — `_REF_KIND_PRIORITY` хелперов строится из неё (прежде — ручная
    # копия). Ридер сортирует по ней в SQL ДО `LIMIT`: вид вне карты получал бы `ELSE 99` и терялся бы при усечении.
    # Ключи — закрытый набор `kinds` хелперов `find_references_to_object`/`find_data_path`.
    _REF_KIND_SQL_PRIORITY: dict[str, int] = {
        "attribute_type": 0,
        "subsystem_content": 1,
        "exchange_plan_content": 2,
        "functional_option_content": 3,
        "event_subscription_source": 4,
        "role_rights": 5,
        "defined_type_content": 6,
        "characteristic_type": 7,
        "owner": 8,
        "based_on": 9,
        "choice_parameter_link": 10,
        "link_by_type": 11,
        "main_form": 12,
        "list_form": 13,
        "default_object_form": 14,
        "default_list_form": 15,
        "command_parameter_type": 16,
        "predefined_characteristic_type": 17,
        "document_journal_content": 18,
        "filter_criterion_type": 19,
        "filter_criterion_content": 20,
        "linked_object": 21,
        "form_attribute_type": 22,
        "form_main_table": 23,
        "form_query": 24,
        # v1.49.0 (Д9, П5): реквизит типа «значения характеристик ПВХ» — строки раскрываются на чтении
        # (`find_characteristic_value_refs`), в `metadata_references` их нет.
        "characteristic_value_type": 25,
        # v1.50.0 (Д9, П9): состав общего реквизита — объекты элементов `Use` (и `Auto` при `AutoUse=Use`).
        "common_attribute_content": 26,
        # v1.50.0 (Д10, П7): объекты текстов запросов макетов СКД — собственный шаг сборки.
        "template_query": 27,
    }

    @_transient_safe(lambda: None)
    def find_metadata_references(
        self,
        ref_object: str,
        kinds: list[str] | None = None,
        limit: int = 1000,
    ) -> list[dict] | None:
        """Find all references to a metadata object via metadata_references table.

        Rows are ORDER-ed by ref_kind priority (CASE WHEN), then path, then used_in,
        so SQL-side LIMIT preserves the highest-priority kinds even if total > limit.

        Args:
            ref_object: canonical reference (e.g. "Catalog.Контрагенты"). Case-insensitive.
            kinds: optional filter by ref_kind values; None = all.
            limit: maximum rows to fetch (full count returned via count_metadata_references).

        Returns:
            list of dicts with keys: source_object, source_category, ref_object,
            ref_kind, used_in, path, line. Or None if metadata_references table
            is missing (caller should fall back to live scan).
        """
        # Build CASE WHEN expression for kind-priority ORDER BY (must be safe-list)
        case_clauses = " ".join(f"WHEN '{k}' THEN {p}" for k, p in self._REF_KIND_SQL_PRIORITY.items())
        priority_expr = f"(CASE ref_kind {case_clauses} ELSE 99 END)"

        with self._lock:
            try:
                conditions = ["py_lower(ref_object) = py_lower(?)"]
                params: list = [ref_object]
                if kinds:
                    placeholders = ",".join("?" for _ in kinds)
                    conditions.append(f"ref_kind IN ({placeholders})")
                    params.extend(kinds)
                where = " AND ".join(conditions)
                sql = (
                    "SELECT source_object, source_category, ref_object, ref_kind, "
                    "used_in, path, line FROM metadata_references "
                    f"WHERE {where} "  # noqa: S608
                    f"ORDER BY {priority_expr}, path, used_in "
                    "LIMIT ?"
                )
                params.append(limit)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None
            return [
                {
                    "source_object": r["source_object"],
                    "source_category": r["source_category"],
                    "ref_object": r["ref_object"],
                    "ref_kind": r["ref_kind"],
                    # v1.45.0 (Д24): строки индекса до релиза — в написании CF
                    "used_in": normalize_used_in(r["used_in"], r["ref_kind"]),
                    "path": r["path"],
                    "line": r["line"],
                }
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def get_module_ids(self, rel_paths: list[str]) -> dict[str, int] | None:
        """``{rel_path: modules.id}`` для перечисленных модулей (v1.45.0, Д10): живые строки перехватов
        получают ``source_module_id`` того же индекса, что и индексные. Пачками по 500 путей; модуля
        нет — ключа нет; ``None`` — таблица недоступна."""
        out: dict[str, int] = {}
        paths = [p for p in dict.fromkeys(rel_paths) if p]
        with self._lock:
            for start in range(0, len(paths), 500):
                chunk = paths[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT id, rel_path FROM modules WHERE rel_path IN ({placeholders})",  # noqa: S608
                    chunk,
                ).fetchall()
                out.update({r["rel_path"]: r["id"] for r in rows})
        return out

    @_transient_safe(lambda: None)
    def find_metadata_refs_from(
        self,
        source_object: str,
        source_category: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 1000,
        *,
        ref_object: str | None = None,
    ) -> list[dict] | None:
        """OUTBOUND metadata references FROM ``source_object`` (v1.19.0).

        v1.45.0: ``ref_object`` (каноническая ссылка, регистр не важен) сужает выборку до ссылок на
        ЭТОТ объект — точечная проверка прямого ребра у узла ``find_data_path``, чья страница усечена.

        The reverse direction of ``find_metadata_references``: "which objects does
        ``source_object`` reference?" (its attribute types, owner, based-on, …).
        Mirrors that method's pattern, INCLUDING its perf profile — ``source_object``
        is stored **bare** (e.g. ``"РеализацияТоваровУслуг"``) and matched via
        ``py_lower(...)``, which is a SCAN, not an ``idx_mref_src`` point-lookup
        (a UDF expression index would need a ``BUILDER_VERSION`` bump — forbidden).
        ``metadata_references`` is object-level (orders of magnitude smaller than
        ``calls``), so the scan is cheap; ``find_data_path`` additionally caps node
        expansion. ``source_category`` (e.g. ``"Documents"``) disambiguates a bare
        name shared by two categories (``Catalog.X`` vs ``Document.X``) and narrows
        the scan via ``idx_mref_category``.

        ``ref_object`` is returned in CANONICAL form (e.g. ``"Catalog.Контрагенты"``).
        Returns None if the table is missing (pre-v9 index) → caller may fall back.
        """
        with self._lock:
            try:
                conditions = ["py_lower(source_object) = py_lower(?)"]
                params: list = [source_object]
                if source_category:
                    conditions.append("source_category = ?")
                    params.append(source_category)
                if kinds:
                    placeholders = ",".join("?" for _ in kinds)
                    conditions.append(f"ref_kind IN ({placeholders})")
                    params.extend(kinds)
                if ref_object:
                    conditions.append("py_lower(ref_object) = py_lower(?)")
                    params.append(ref_object)
                where = " AND ".join(conditions)
                sql = (
                    "SELECT source_object, source_category, ref_object, ref_kind, "
                    "used_in, path, line FROM metadata_references "
                    f"WHERE {where} "  # noqa: S608
                    "LIMIT ?"
                )
                params.append(limit)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None
            return [
                {
                    "source_object": r["source_object"],
                    "source_category": r["source_category"],
                    "ref_object": r["ref_object"],
                    "ref_kind": r["ref_kind"],
                    # v1.45.0 (Д24): строки индекса до релиза — в написании CF
                    "used_in": normalize_used_in(r["used_in"], r["ref_kind"]),
                    "path": r["path"],
                    "line": r["line"],
                }
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def count_metadata_references(
        self,
        ref_object: str,
        kinds: list[str] | None = None,
    ) -> dict | None:
        """Return {'total': int, 'by_kind': {kind: count}} or None if table missing."""
        with self._lock:
            try:
                conditions = ["py_lower(ref_object) = py_lower(?)"]
                params: list = [ref_object]
                if kinds:
                    placeholders = ",".join("?" for _ in kinds)
                    conditions.append(f"ref_kind IN ({placeholders})")
                    params.extend(kinds)
                where = " AND ".join(conditions)
                rows = self._conn.execute(
                    f"SELECT ref_kind, COUNT(*) AS cnt FROM metadata_references "  # noqa: S608
                    f"WHERE {where} GROUP BY ref_kind",
                    params,
                ).fetchall()
            except sqlite3.OperationalError:
                return None
            by_kind = {r["ref_kind"]: r["cnt"] for r in rows}
            return {"total": sum(by_kind.values()), "by_kind": by_kind}

    @_transient_safe(lambda: None)
    def find_code_usages(
        self,
        object_ref: str,
        kind: str | None = None,
        limit: int = 1000,
    ) -> list[dict] | None:
        """Find reverse code-usages of a metadata object via metadata_code_usages.

        Indexed exact-match on ``object_ref_key`` (= ``object_ref.lower()``) — a
        plain, Cyrillic-aware case-insensitive lookup without the py_lower UDF.

        Args:
            object_ref: canonical reference (e.g. "Document.ПриобретениеТоваровУслуг").
            kind: optional filter — 'manager' | 'ref_type' | 'query'.
            limit: maximum rows to fetch.

        Returns:
            list of dicts {path, object_name, category, module_type, line, kind, member}
            (JOIN to modules), or None if the metadata_code_usages table is missing
            (caller should fall back / report a stale index).
        """
        with self._lock:
            try:
                conditions = ["u.object_ref_key = ?"]
                params: list = [object_ref.lower()]
                if kind:
                    conditions.append("u.usage_kind = ?")
                    params.append(kind)
                where = " AND ".join(conditions)
                sql = (
                    "SELECT mod.rel_path AS path, mod.object_name AS object_name, "
                    "mod.category AS category, mod.module_type AS module_type, "
                    "u.line AS line, u.usage_kind AS kind, u.member_path AS member "
                    "FROM metadata_code_usages u "
                    "JOIN modules mod ON mod.id = u.module_id "
                    f"WHERE {where} "  # noqa: S608
                    "ORDER BY mod.rel_path, u.line "
                    "LIMIT ?"
                )
                params.append(limit)
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return None
            return [
                {
                    "path": r["path"],
                    "object_name": r["object_name"],
                    "category": r["category"],
                    "module_type": r["module_type"],
                    "line": r["line"],
                    "kind": r["kind"],
                    "member": r["member"],
                }
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def count_code_usages(
        self,
        object_ref: str,
        kind: str | None = None,
    ) -> dict | None:
        """Return {'total': int, 'by_kind': {kind: count}} or None if table missing."""
        with self._lock:
            try:
                conditions = ["object_ref_key = ?"]
                params: list = [object_ref.lower()]
                if kind:
                    conditions.append("usage_kind = ?")
                    params.append(kind)
                where = " AND ".join(conditions)
                rows = self._conn.execute(
                    f"SELECT usage_kind, COUNT(*) AS cnt FROM metadata_code_usages "  # noqa: S608
                    f"WHERE {where} GROUP BY usage_kind",
                    params,
                ).fetchall()
            except sqlite3.OperationalError:
                return None
            by_kind = {r["usage_kind"]: r["cnt"] for r in rows}
            return {"total": sum(by_kind.values()), "by_kind": by_kind}

    # ── v16: объявленный состав конфигурации ──────────────────────────────
    #
    # Все методы гейтятся ``has_declared_composition`` (однократная проба
    # поколения при открытии ридера): на v15-базе таблиц нет, и безусловный
    # SELECT дал бы OperationalError, который ``@_transient_safe`` деградирует в
    # ``None`` — неотличимо от «таблица пуста». ``None`` здесь означает РОВНО
    # «канал недоступен», а ``[]`` — «доступен и пуст».

    @_transient_safe(lambda: None)
    def get_declared_register_records(self, document_ref: str) -> list[str] | None:
        """Объявленный состав движений документа — канонические ссылки регистров."""
        if not self.has_declared_composition:
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT register_ref FROM declared_register_records "
                "WHERE py_lower(document_ref) = py_lower(?) ORDER BY register_ref",
                (document_ref,),
            ).fetchall()
            return [r["register_ref"] for r in rows]

    @_transient_safe(lambda: None)
    def get_declaring_documents(self, register_name: str) -> list[str] | None:
        """Обратный ход объявленного состава (v1.47.0, issue #42): имена документов, объявивших регистр с этим именем
        в движениях, — любого из четырёх видов регистров, без повторов, без порядка (его задаёт хелпер). Имя
        сравнивается как у ``get_register_writers`` (v1.49.0 — ``py_lower`` с обеих сторон: без учёта регистра букв и в
        кириллице), поэтому ответ ``find_register_writers`` внутри себя не расходится. ``None`` — канал недоступен
        (индекс до v16)."""
        if not self.has_declared_composition:
            return None
        refs = [f"{head}.{register_name}" for head in _REGISTER_REF_HEADS]
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT document_ref FROM declared_register_records "
                f"WHERE py_lower(register_ref) IN ({', '.join(['py_lower(?)'] * len(refs))})",  # noqa: S608
                refs,
            ).fetchall()
            prefix = "Document."
            return [
                r["document_ref"][len(prefix) :] if r["document_ref"].startswith(prefix) else r["document_ref"]
                for r in rows
            ]

    @_transient_safe(lambda: None)
    def get_common_module_props(self, name: str = "", flag: str = "", limit: int = 200) -> dict | None:
        """Страница свойств общих модулей И полное число совпавших — ОДНИМ запросом.

        ``flag`` — имя булева свойства (``privileged``, ``global``, ``server_call``…)
        ЛИБО значение ``ReturnValuesReuse`` (``DuringSession``, ``DuringRequest``,
        ``DontUse``). Редкие значения и есть самые полезные: на боевой конфигурации
        привилегированных модулей 2, глобальных 40 при 3918 общих модулях.

        Args:
            name: фрагмент имени модуля (пусто = все).
            flag: см. выше; пусто = без фильтра по свойству.
            limit: размер страницы. ``0`` даёт пустую страницу при сохранённом
                   ``total``; отрицательное отсекается (``LIMIT -1`` в SQLite —
                   это «без ограничения», а неограниченный дамп здесь запрещён).

        Returns:
            ``{"modules": [{module_name, global, server, server_call, privileged,
            external_connection, client_managed, client_ordinary,
            return_values_reuse, file}], "total": int}`` либо ``None`` (индекс
            старше v16 / таблицы нет / транзиентное состояние пересборки).
            ``total`` — сколько ВСЕГО совпало, а не длина страницы.

        **Форма возврата сменилась в v1.39.0** (было — голый ``list``): до релиза
        ``LIMIT`` не ставился вовсе, и `flag='DontUse'` отдавал 3 835 строк одним
        ответом. Приём взят у соседнего ``get_templates``: страница и ПОЛНЫЙ счёт
        читаются ``COUNT(*) OVER ()`` из ОДНОГО снимка, поэтому пересборка на месте
        (безопасная под открытым RO-ридером) не может развести их по поколениям.
        В SQL уезжает ``max(1, limit)``, а страница режется в Python: оконный счёт
        приезжает КОЛОНКОЙ строки, и при ``LIMIT 0`` он обнулился бы вместе с ней —
        ноль совпадений и ноль запрошенных строк обязаны выглядеть по-разному.
        """
        if not self.has_declared_composition:
            return None
        eff_limit = max(0, int(limit))
        sql = (
            "SELECT module_name, global_, server, server_call, privileged, external_connection, "
            "client_managed, client_ordinary, return_values_reuse, file, COUNT(*) OVER () AS match_total "
            "FROM common_module_props"
        )
        where: list[str] = []
        params: list = []
        if name:
            where.append("py_lower(module_name) LIKE py_lower(?) ESCAPE '\\'")
            params.append(_like_contains(name))
        flag_key = (flag or "").strip()
        if flag_key:
            column = _COMMON_MODULE_FLAG_COLUMNS.get(flag_key.lower())
            if column:
                where.append(f"{column} = 1")  # noqa: S608 — колонка из белого списка
            else:
                where.append("py_lower(return_values_reuse) = py_lower(?)")
                params.append(flag_key)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY module_name LIMIT ?"
        params.append(max(1, eff_limit))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return {
                "modules": [
                    {
                        "module_name": r["module_name"],
                        "global": bool(r["global_"]),
                        "server": bool(r["server"]),
                        "server_call": bool(r["server_call"]),
                        "privileged": bool(r["privileged"]),
                        "external_connection": bool(r["external_connection"]),
                        "client_managed": bool(r["client_managed"]),
                        "client_ordinary": bool(r["client_ordinary"]),
                        "return_values_reuse": r["return_values_reuse"] or "",
                        "file": r["file"],
                    }
                    for r in rows[:eff_limit]
                ],
                # Пустая выборка — честный ноль. Пустая СТРАНИЦА при limit=0 — нет:
                # счёт берётся из строки, прочитанной ДО среза.
                "total": int(rows[0]["match_total"]) if rows else 0,
            }

    @_transient_safe(lambda: None)
    def get_constant(self, name: str) -> dict | None:
        """Константа по ТОЧНОМУ имени: ``{name, synonym, value_type, file}``."""
        if not self.has_declared_composition:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT name, synonym, value_type, file FROM constants WHERE py_lower(name) = py_lower(?)",
                (name,),
            ).fetchone()
            if row is None:
                return None
            return {
                "name": row["name"],
                "synonym": row["synonym"] or "",
                "value_type": row["value_type"] or "",
                "file": row["file"],
            }

    @_transient_safe(lambda: None)
    def get_templates(
        self,
        owner: str = "",
        name: str = "",
        template_type: str = "",
        limit: int = 200,
    ) -> dict | None:
        """Страница макетов И полное число совпавших — ОДНИМ запросом.

        Returns:
            ``{"templates": [{owner_ref, name, synonym, template_type, file}],
            "total": int}`` либо ``None`` (индекс старше v16 / таблицы нет).
            ``owner_ref`` пуст у ОБЩИХ макетов.

        **Почему один запрос, а не выдача плюс отдельный COUNT.** Два независимых
        SELECT-а — это два снимка: между ними пересборка на месте (а она в проекте
        объявлена безопасной под ОТКРЫТЫМ read-only ридером) успевает сменить
        поколение таблицы, и страница поехала бы из одного, а ``total`` — из
        другого. Хуже того, отдельный счёт может штатно деградировать в ``None``
        через ``@_transient_safe``, и вызывающему остаётся либо выдумать ``total``,
        либо объявить неполноту — то есть у ответа появляется состояние, которого
        он не обязан иметь.

        ``COUNT(*) OVER ()`` вычисляется ДО ``LIMIT`` (оконные функции — последний
        шаг перед ним), поэтому одна выборка даёт и страницу, и ПОЛНЫЙ счёт из
        ОДНОГО снимка. Требует SQLite ≥ 3.25 (2018); проект требует Python ≥ 3.10
        (2021), так что порог заведомо ниже любого поддерживаемого окружения.

        **``limit=0`` не имеет права обнулить счёт (v1.39.0).** Оконный счётчик
        приезжает КОЛОНКОЙ строки: при ``LIMIT 0`` строк нет, и формула
        ``rows[0]["match_total"] if rows else 0`` выдала бы честный на вид ноль там,
        где совпадений три. Поэтому в SQL уезжает ``max(1, limit)``, а страница
        режется в Python — цена ровно одна лишняя прочитанная строка на запросе,
        который страницы не просил. Отрицательное значение тоже отсекается: в SQLite
        ``LIMIT -1`` означает «без ограничения», и отдавать через него весь набор
        запрещено политикой проекта (см. ``_coerce_bound`` в ``bsl_helpers``).
        """
        if not self.has_declared_composition:
            return None
        # Публичная граница страницы; в SQL уедет max(1, …) — см. докстринг.
        eff_limit = max(0, int(limit))
        where: list[str] = []
        params: list = []
        if owner:
            where.append("py_lower(owner_ref) = py_lower(?)")
            params.append(owner)
        if name:
            where.append("py_lower(name) LIKE py_lower(?) ESCAPE '\\'")
            params.append(_like_contains(name))
        if template_type:
            where.append("py_lower(template_type) = py_lower(?)")
            params.append(template_type)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        sql = (
            "SELECT owner_ref, name, synonym, template_type, file, COUNT(*) OVER () AS match_total "
            f"FROM templates{clause} ORDER BY owner_ref, name LIMIT ?"  # noqa: S608 — clause из литералов
        )
        params.append(max(1, eff_limit))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return {
                "templates": [
                    {
                        "owner_ref": r["owner_ref"] or "",
                        "name": r["name"],
                        "synonym": r["synonym"] or "",
                        "template_type": r["template_type"] or "",
                        "file": r["file"],
                    }
                    for r in rows[:eff_limit]
                ],
                # Пустая выборка — честный ноль: строк нет, значит и совпадений нет.
                # А вот пустая СТРАНИЦА при limit=0 — не ноль: счёт берётся из
                # прочитанной строки ДО среза, иначе он бы обнулился вместе с ней.
                "total": int(rows[0]["match_total"]) if rows else 0,
            }

    @_transient_safe(lambda: None)
    def get_flagged_roles(self) -> list[dict] | None:
        """Роли с взведённым ``setForNewObjects``: ``[{role_name, file}]``."""
        if not self.has_declared_composition:
            return None
        with self._lock:
            rows = self._conn.execute(
                "SELECT role_name, file FROM role_flags WHERE set_for_new_objects = 1 ORDER BY role_name"
            ).fetchall()
            return [{"role_name": r["role_name"], "file": r["file"]} for r in rows]

    @_transient_safe(lambda: None)
    def get_role_exclusions(self, object_name: str = "", role_name: str = "") -> list[dict] | None:
        """Исключения флагованных ролей. ``object_name`` сравнивается ТОЧНО."""
        if not self.has_declared_composition:
            return None
        sql = "SELECT role_name, object_name, right_name, file FROM role_exclusions"
        where: list[str] = []
        params: list = []
        if object_name:
            where.append("py_lower(object_name) = py_lower(?)")
            params.append(object_name)
        if role_name:
            where.append("py_lower(role_name) = py_lower(?)")
            params.append(role_name)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY role_name, object_name, right_name"
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [
                {
                    "role_name": r["role_name"],
                    "object_name": r["object_name"],
                    "right_name": r["right_name"],
                    "file": r["file"],
                }
                for r in rows
            ]

    def _find_defined_type_locked(self, name: str) -> dict | None:
        """INTERNAL, LOCKLESS вариант ``find_defined_type``: caller ДЕРЖИТ ``self._lock``.

        Выделен ради ``_defined_type_members``, который зовётся классификатором
        подписок уже из-под ридерского lock: ``self._lock`` — плоский
        ``threading.Lock``, не ``RLock``, и повторный захват = вечное зависание.
        Внешний вызывающий обязан брать ПУБЛИЧНЫЙ ``find_defined_type``.
        """
        try:
            row = self._conn.execute(
                "SELECT name, type_refs_json, path FROM defined_types WHERE py_lower(name) = py_lower(?)",
                (name,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        try:
            types = json.loads(row["type_refs_json"])
        except (ValueError, TypeError):
            types = []
        return {"name": row["name"], "types": types, "path": row["path"]}

    @_transient_safe(lambda: None)
    def find_defined_type(self, name: str) -> dict | None:
        """Public, LOCKED wrapper over ``_find_defined_type_locked``.

        Returns {name, types: list[str], path} or None if table missing or not found.
        """
        with self._lock:
            return self._find_defined_type_locked(name)

    def close(self) -> None:
        """Close the database connection."""
        with self._lock:
            self._conn.close()
