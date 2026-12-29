"""Detection of 1C configuration extensions and method overrides.

Determines whether a given source directory is a main configuration or an
extension, discovers nearby extensions/main configs, and performs targeted
scanning of BSL files for interception annotations.
"""

from __future__ import annotations

import os
import re
import stat
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from rlm_tools_bsl.bsl_knowledge import mask_comments_and_strings
from rlm_tools_bsl.format_detector import parse_bsl_path
from rlm_tools_bsl.helpers import _SKIP_DIRS


class ConfigRole(Enum):
    MAIN = "main"
    EXTENSION = "extension"
    UNKNOWN = "unknown"


@dataclass
class ExtensionInfo:
    path: str
    role: ConfigRole
    name: str = ""
    purpose: str = ""  # "AddOn", "Customization", "Fix", ""
    name_prefix: str = ""
    source_format: str = ""  # "cf" or "edt"


@dataclass
class ExtensionContext:
    current: ExtensionInfo
    nearby_extensions: list[ExtensionInfo] = field(default_factory=list)
    nearby_main: ExtensionInfo | None = None
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# XML namespace maps (minimal — only what's needed for Configuration root)
# ---------------------------------------------------------------------------
_NS_CF = "http://v8.1c.ru/8.3/MDClasses"
_NS_MDO = "http://g5.1c.ru/v8/dt/metadata/mdclass"

# Annotation regex for BSL extension overrides
_ANNOTATION_RE = re.compile(
    r"&(Перед|После|Вместо|ИзменениеИКонтроль)\s*\(\s*\"([^\"]+)\"\s*\)",
    re.IGNORECASE,
)

# Procedure/function definition following an annotation.
# Префикс Асинх/Async обязателен: без него перехват асинхронной функции
# оставался с пустым extension_method.
_PROC_DEF_RE = re.compile(
    r"^\s*(?:(?:Асинх|Async)\s+)?(?:Процедура|Функция|Procedure|Function)\s+(\w+)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# CF format (Configuration.xml under default namespace)
# ---------------------------------------------------------------------------


def _parse_config_xml(xml_path: str, directory: str) -> ExtensionInfo | None:
    """Parse CF-format Configuration.xml and determine role.

    LookupError — незнакомая кодировка в XML-декларации (`encoding="x-invalid"`):
    ElementTree бросает именно её, а НЕ ParseError. Без перехвата один битый
    дескриптор в радиусе скана СОСЕДЕЙ убивал весь `rlm_start`
    (`Session init failed: LookupError`), хотя сама сессия к этому каталогу
    отношения не имеет. Семантика поиска не меняется: файл, который нельзя
    разобрать, и раньше означал «здесь конфигурации нет».
    """
    try:
        props = _read_cf_properties(xml_path)
    except (ET.ParseError, OSError, LookupError):
        return None
    if props is None:
        return None

    ns = {"md": _NS_CF}
    name = _el_text(props, "Name", ns)
    name_prefix = _el_text(props, "NamePrefix", ns)
    ext_purpose = _el_text(props, "ConfigurationExtensionPurpose", ns)

    if ext_purpose:
        role = ConfigRole.EXTENSION
    else:
        role = ConfigRole.MAIN

    return ExtensionInfo(
        path=directory,
        role=role,
        name=name,
        purpose=ext_purpose,
        name_prefix=name_prefix,
        source_format="cf",
    )


def _read_cf_properties(xml_path: str) -> ET.Element | None:
    """``<Properties>`` конфигурации из ``Configuration.xml``; остаток файла не читается.

    За ``Properties`` идёт ``ChildObjects`` — перечень всех объектов, у крупной конфигурации это почти весь файл.
    Детектор разбирает дескриптор каждого соседа на каждом `rlm_start` и каждой сборке индекса, а нужны ему
    четыре свойства из начала. Тот же приём, что у ``format_detector._is_cf_descriptor``.
    """
    configuration = (f"{{{_NS_CF}}}Configuration", "Configuration")
    properties = (f"{{{_NS_CF}}}Properties", "Properties")
    depth = 0
    inside = False  # внутри <MetaDataObject><Configuration>
    with open(xml_path, "rb") as fh:
        for event, el in ET.iterparse(fh, events=("start", "end")):
            if event == "start":
                depth += 1
                if depth == 2:
                    inside = el.tag in configuration
                continue
            if inside and depth == 3 and el.tag in properties:
                return el
            depth -= 1
            if inside and depth == 1:
                return None
    return None


def _el_text(parent, tag: str, ns: dict) -> str:
    """Get text of a child element (try with and without namespace)."""
    el = parent.find(f"md:{tag}", ns)
    if el is None:
        el = parent.find(tag)
    if el is not None and el.text:
        return el.text.strip()
    return ""


# ---------------------------------------------------------------------------
# EDT format (Configuration.mdo under mdclass namespace)
# ---------------------------------------------------------------------------


def _parse_config_mdo(mdo_path: str, directory: str) -> ExtensionInfo | None:
    """Parse EDT-format Configuration.mdo and determine role.

    Набор перехватываемых исключений — тот же, что у CF (см. `_parse_config_xml`).
    """
    try:
        tree = ET.parse(mdo_path)
    except (ET.ParseError, OSError, LookupError):
        return None

    root = tree.getroot()

    # Root element is <mdclass:Configuration ...>
    # Direct children: <name>, <namePrefix>, <configurationExtensionPurpose>, <extension>
    name = _mdo_child_text(root, "name")
    name_prefix = _mdo_child_text(root, "namePrefix")
    ext_purpose = _mdo_child_text(root, "configurationExtensionPurpose")

    # Also check for <extension xsi:type="mdclassExtension:ConfigurationExtension">
    has_extension_el = False
    for child in root:
        local = _local_tag(child.tag)
        if local == "extension":
            has_extension_el = True
            break

    if ext_purpose or has_extension_el:
        role = ConfigRole.EXTENSION
    else:
        role = ConfigRole.MAIN

    return ExtensionInfo(
        path=directory,
        role=role,
        name=name,
        purpose=ext_purpose,
        name_prefix=name_prefix,
        source_format="edt",
    )


def _mdo_child_text(parent, local_name: str) -> str:
    """Get text of a direct child by local tag name (ignoring namespace)."""
    for child in parent:
        if _local_tag(child.tag) == local_name:
            return (child.text or "").strip()
    return ""


def _local_tag(tag: str) -> str:
    """Strip namespace from an XML tag: '{ns}local' -> 'local'."""
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


# ---------------------------------------------------------------------------
# Single-directory detection
# ---------------------------------------------------------------------------


def resolve_config_root(base_path: str) -> tuple[str, list[ExtensionInfo]]:
    """Resolve a 1C-configuration root from a container-style path.

    Contract (issue #11):

    1. If ``base_path/Configuration.xml`` exists → CF-root, return as-is.
    2. If ``base_path/Configuration/Configuration.mdo`` exists → EDT-root, return as-is.
    3. Otherwise scan direct subdirectories only (depth = 1, no wrapper
       recursion like ``_detect_single``). For each subdir parse
       ``Configuration.xml`` or ``Configuration.mdo`` if present.

    Selection rules for MAIN candidates in direct subdirectories:

    * 0 MAIN → return ``base_path`` unchanged (no candidates).
    * 1 MAIN → return that subdir as effective path.
    * Multiple MAIN → if exactly one is named ``cf`` (case-insensitive), use it
      as tie-breaker. Otherwise return ``base_path`` and the full list of
      candidates; caller decides whether to fail-fast.

    The heuristic deliberately does **not** reuse ``_detect_single`` because
    that function recurses through wrapper-dirs (level+1). Here we need an
    exact depth-1 contract.
    """
    try:
        base = Path(base_path)
        if not base.is_dir():
            return (base_path, [])

        # Step 1 — direct CF root
        if (base / "Configuration.xml").is_file():
            return (base_path, [])

        # Step 2 — direct EDT root
        if (base / "Configuration" / "Configuration.mdo").is_file():
            return (base_path, [])

        # Step 3 — scan direct subdirectories only
        try:
            entries = list(base.iterdir())
        except OSError:
            return (base_path, [])

        main_candidates: list[ExtensionInfo] = []
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            if entry.name in _SKIP_DIRS or entry.name.startswith("."):
                continue

            info: ExtensionInfo | None = None
            sub_xml = entry / "Configuration.xml"
            if sub_xml.is_file():
                info = _parse_config_xml(str(sub_xml), str(entry))
            else:
                sub_mdo = entry / "Configuration" / "Configuration.mdo"
                if sub_mdo.is_file():
                    info = _parse_config_mdo(str(sub_mdo), str(entry))

            if info is not None and info.role == ConfigRole.MAIN:
                main_candidates.append(info)

        if len(main_candidates) == 0:
            return (base_path, [])
        if len(main_candidates) == 1:
            return (main_candidates[0].path, main_candidates)

        # Multiple MAINs — try `cf` tie-breaker
        cf_matches = [c for c in main_candidates if Path(c.path).name.lower() == "cf"]
        if len(cf_matches) == 1:
            return (cf_matches[0].path, main_candidates)

        # Ambiguous — caller decides what to do
        return (base_path, main_candidates)
    except OSError:
        return (base_path, [])


class _DirScan:
    """Содержимое каталогов в пределах ОДНОГО вызова детектора.

    Скан соседей спрашивает у каталога одно и то же по нескольку раз: каталог ли это, лежит ли в нём
    дескриптор, какие у него подкаталоги, — а на уровне −2 заново обходит только что осмотренный уровень −1.
    Каждый вопрос был отдельным системным вызовом, и цена `rlm_start` и сборки индекса росла с числом папок
    рядом с проектом. ``os.scandir`` отвечает на все эти вопросы одним чтением каталога.

    Память живёт ровно один вызов: между вызовами дерево могло измениться.
    """

    def __init__(self) -> None:
        self._memo: dict[str, tuple[list[tuple[str, bool]], frozenset[str]]] = {}
        self._mdo: dict[str, str | None] = {}

    def _read(self, directory: str) -> tuple[list[tuple[str, bool]], frozenset[str]]:
        cached = self._memo.get(directory)
        if cached is not None:
            return cached
        subdirs: list[tuple[str, bool]] = []
        names: set[str] = set()
        with os.scandir(directory) as entries:
            for entry in entries:
                names.add(entry.name.lower())
                if entry.name in _SKIP_DIRS or entry.name.startswith("."):
                    continue
                linked = _is_link(entry)
                if linked or entry.is_dir():
                    subdirs.append((entry.path, linked))
        self._memo[directory] = found = (subdirs, frozenset(names))
        return found

    def subdirs(self, directory: str) -> list[tuple[str, bool]]:
        """``(путь, ссылка ли)`` подкаталогов без служебных и скрытых, в порядке чтения каталога.

        Куда ведёт ссылка, здесь не проверяется — это делает ``_is_subdir`` у потребителя, чтобы ошибка
        одной ссылки не стоила всего каталога. ``OSError``, если каталог не читается.
        """
        return self._read(directory)[0]

    def has_file(self, directory: str, name: str) -> bool:
        """Есть ли в каталоге файл *name*.

        Прочитанный список отвечает только «точно нет», и регистр сравнивается свободно: на Windows и macOS
        ``configuration.xml`` — тот же файл. «Есть» и каталог без права на чтение решает файловая система.
        """
        try:
            if name.lower() not in self._read(directory)[1]:
                return False
        except OSError:
            pass
        return _is_file(os.path.join(directory, name))

    def find_mdo(self, directory: str) -> str | None:
        """Путь к ``Configuration.mdo`` в непосредственном подкаталоге *directory* либо ``None``."""
        if directory not in self._mdo:
            try:
                subdirs = self.subdirs(directory)
            except OSError:
                subdirs = []
            # Проверка имени вместо чтения подкаталога: им бывает `Catalogs` с тысячами объектов.
            candidates = (
                os.path.join(path, "Configuration.mdo") for path, linked in subdirs if _is_subdir(path, linked)
            )
            self._mdo[directory] = next(filter(_is_file, candidates), None)
        return self._mdo[directory]


def _is_file(path: str) -> bool:
    """``Path(path).is_file()`` без накладных расходов ``pathlib``: проверок десятки тысяч, и почти все — «нет»."""
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return Path(path).is_file()


def _is_link(entry: os.DirEntry) -> bool:
    """Ведёт ли запись в другое место: symlink либо junction (для junction ``is_symlink()`` отвечает False)."""
    if entry.is_symlink():
        return True
    if os.name != "nt":
        return False
    # Атрибуты на Windows приходят вместе с самой записью: обращения к диску здесь нет.
    return bool(entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_subdir(path: str, linked: bool) -> bool:
    return not linked or Path(path).is_dir()


def _detect_single(directory: str) -> ExtensionInfo | None:
    """Detect whether *directory* is a 1C configuration (main or extension).

    Checks:
    1. Configuration.xml in directory root (CF format)
    2. Any subdirectory containing Configuration.mdo (EDT format)
    3. One level of subdirectories for the same checks (wrapper dirs)

    Returns ExtensionInfo or None if not a 1C configuration.
    """
    try:
        scan = _DirScan()
        root = str(Path(directory))  # `directory` приходит от вызывающего и может быть не нормализован

        # 1. Check Configuration.xml directly
        if scan.has_file(root, "Configuration.xml"):
            result = _parse_config_xml(os.path.join(root, "Configuration.xml"), directory)
            if result is not None:
                return result

        # 2. Check */Configuration.mdo (EDT: Configuration/Configuration.mdo)
        result = _scan_for_mdo(root, scan)
        if result is not None:
            result.path = directory
            return result

        # 3. One level deeper: check each subdirectory
        for path, linked in scan.subdirs(root):
            if not _is_subdir(path, linked):
                continue
            path = str(Path(path))  # `.` даёт `./имя`

            # CF: subdir/Configuration.xml
            if scan.has_file(path, "Configuration.xml"):
                result = _parse_config_xml(os.path.join(path, "Configuration.xml"), path)
                if result is not None:
                    return result

            # EDT: subdir/*/Configuration.mdo
            result = _scan_for_mdo(path, scan)
            if result is not None:
                return result

        return None
    except OSError:
        return None


def _detect_all(directory: str, scan: _DirScan) -> list[ExtensionInfo]:
    """Detect ALL 1C configurations inside *directory* (main or extensions).

    Unlike ``_detect_single`` which returns the first match, this function
    collects every configuration found — important for container directories
    like ``src/cfe/`` that hold several extensions.
    """
    results: list[ExtensionInfo] = []
    try:
        # 1. Check Configuration.xml directly
        if scan.has_file(directory, "Configuration.xml"):
            result = _parse_config_xml(os.path.join(directory, "Configuration.xml"), directory)
            if result is not None:
                results.append(result)
                return results  # directory itself is a config — no deeper scan

        # 2. Check */Configuration.mdo (EDT: Configuration/Configuration.mdo)
        result = _scan_for_mdo(directory, scan)
        if result is not None:
            results.append(result)
            return results  # directory itself is EDT config

        # 3. One level deeper: check each subdirectory
        for path, linked in scan.subdirs(directory):
            if not _is_subdir(path, linked):
                continue

            # CF: subdir/Configuration.xml
            if scan.has_file(path, "Configuration.xml"):
                info = _parse_config_xml(os.path.join(path, "Configuration.xml"), path)
                if info is not None:
                    results.append(info)
                    continue  # found config in this subdir, skip mdo check

            # EDT: subdir/*/Configuration.mdo
            info = _scan_for_mdo(path, scan)
            if info is not None:
                results.append(info)

        return results
    except OSError:
        return results


def _scan_for_mdo(directory: str, scan: _DirScan) -> ExtensionInfo | None:
    """Look for Configuration.mdo in immediate subdirectories of *directory*."""
    mdo = scan.find_mdo(directory)
    return _parse_config_mdo(mdo, directory) if mdo is not None else None


# ---------------------------------------------------------------------------
# Context detection (main entry point)
# ---------------------------------------------------------------------------


def detect_extension_context(base_path: str) -> ExtensionContext:
    """Detect extension context for *base_path*.

    1. Determines if base_path is a main config or extension.
    2. Scans sibling directories (1-2 levels up) for related configs.
    3. Generates warnings for the AI agent.
    """
    current = _detect_single(base_path) or ExtensionInfo(
        path=base_path,
        role=ConfigRole.UNKNOWN,
    )

    siblings: list[ExtensionInfo] = []
    # Resolved paths of everything already collected. Kept as a set because the
    # dedup below used to re-`resolve()` every accumulated sibling for every new
    # one: quadratic in the number of neighbouring directories, and each
    # comparison a syscall. Measured on tmpfs: 100 neighbours 0.30s, 400 4.40s,
    # 800 17.13s -- paid on every rlm_start.
    seen_sibling_paths: set[Path] = set()
    base = Path(base_path).resolve()
    scan = _DirScan()

    # Scan siblings at parent level (-1), then grandparent (-2) if needed
    for level in range(1, 3):
        ancestor = base
        for _ in range(level):
            ancestor = ancestor.parent
        if ancestor == base or not ancestor.is_dir():
            continue

        found_any = False
        try:
            entries = sorted(scan.subdirs(str(ancestor)), key=lambda e: os.path.basename(e[0]))
        except OSError:
            continue

        for path, linked in entries:
            try:
                if not _is_subdir(path, linked):
                    continue
            except OSError:
                continue
            # `ancestor` уже разрешён, поэтому обычный подкаталог разрешать незачем: на Windows это
            # открытие каталога на каждого соседа.
            resolved_entry = Path(path).resolve() if linked else Path(path)
            if resolved_entry == base:
                continue
            infos = _detect_all(str(resolved_entry), scan)
            for info in infos:
                # Avoid duplicates (same resolved path)
                resolved_info = Path(info.path).resolve()
                # v1.44.0: на уровне −2 каталог-предок содержит саму конфигурацию, и _detect_all
                # находит её же — она не сосед себе (раньше nearby_main основной был ею самой).
                if resolved_info == base:
                    continue
                if resolved_info not in seen_sibling_paths:
                    seen_sibling_paths.add(resolved_info)
                    siblings.append(info)
                    found_any = True

        if found_any:
            break  # found at this level, no need to go higher

    # Partition siblings
    nearby_extensions = [s for s in siblings if s.role == ConfigRole.EXTENSION]
    nearby_mains = [s for s in siblings if s.role == ConfigRole.MAIN]
    # v1.44.0: «соседняя основная» имеет смысл только для расширения (и неизвестной роли). У
    # основной конфигурации это был посторонний проект из общего каталога репозиториев или
    # соседняя версия выгрузки — и он уезжал агенту в rlm_start.extension_context.nearby_main.
    nearby_main = nearby_mains[0] if nearby_mains and current.role != ConfigRole.MAIN else None

    # Build warnings
    warnings = _build_warnings(current, nearby_extensions, nearby_main)

    return ExtensionContext(
        current=current,
        nearby_extensions=nearby_extensions,
        nearby_main=nearby_main,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Root topology foundation (v1.34.0)
# ---------------------------------------------------------------------------
# Единственный способ построить ключ корня. Обе стороны провода (server и
# make_bsl_helpers) обязаны звать ИМЕННО его: иначе Windows-регистр либо
# разделитель превратят переданное metadata-имя в basename-fallback, а
# переданная карта имён — в мёртвый груз.


def root_key(path) -> str:
    """Нормализованный ключ корня: ``normcase(fspath(Path(path).resolve()))``."""
    return os.path.normcase(os.fspath(Path(path).resolve()))


def _safe_resolved(path) -> Path | None:
    try:
        return Path(path).resolve()
    except (OSError, ValueError):
        return None


def path_within_root(candidate: Path, root: Path) -> bool:
    """True, если *candidate* равен *root* либо лежит под ним.

    Сравнение идёт по УЖЕ разрешённым путям и покомпонентно (``relative_to``),
    поэтому ``.../Ext`` не совпадает с ``.../Ext2``.
    """
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def validate_root_topology(base_path, extension_paths) -> None:
    """Проверить, что base и все extension-roots — попарно непересекающиеся деревья.

    Равенство и containment в ЛЮБУЮ сторону запрещены: иначе один физический
    файл попал бы в каталог дважды (main-строкой и ext-строкой), а
    ``total``/``unique``/owner стали бы недостоверными молча. Нерезолвящийся
    extension-root пропускается — его судьбу решает обычный runtime-путь
    (``_ext_metadata_scan_failed``), а не topology-гард.

    Raises:
        ValueError: при equality либо containment любой пары корней.
    """
    base_resolved = _safe_resolved(base_path)
    if base_resolved is None:
        return
    resolved: list[tuple[str, Path]] = []
    for raw in extension_paths or []:
        ext_resolved = _safe_resolved(raw)
        if ext_resolved is None:
            continue
        if ext_resolved == base_resolved:
            raise ValueError(f"extension root coincides with the sandbox base: {raw!r}")
        if path_within_root(ext_resolved, base_resolved):
            raise ValueError(f"extension root is nested inside the sandbox base: {raw!r}")
        if path_within_root(base_resolved, ext_resolved):
            raise ValueError(f"sandbox base is nested inside the extension root: {raw!r}")
        for other_raw, other in resolved:
            if ext_resolved == other or path_within_root(ext_resolved, other) or path_within_root(other, ext_resolved):
                raise ValueError(f"extension roots overlap: {other_raw!r} and {raw!r}")
        resolved.append((raw, ext_resolved))


def filter_alias_extension_infos(current_path, nearby: list[ExtensionInfo]) -> list[ExtensionInfo]:
    """Убрать из *nearby* alias-кандидатов, физически лежащих внутри current root.

    Детектор ходит по СОСЕДНИМ каталогам, и directory symlink/junction рядом с
    базой может указывать внутрь самой базы. Такой кандидат — не соседний
    source-root, а второй путь к уже учтённому дереву: пропустив его в BSL
    transport, мы получили бы либо topology-отказ штатного ``rlm_start``, либо
    двойной учёт тех же файлов. Публичный return ``detect_extension_context`` и
    его index-builder/override consumers НЕ меняются — фильтр применяется только
    на границе BSL-хелперов.
    """
    current_resolved = _safe_resolved(current_path)
    if current_resolved is None:
        return list(nearby or [])
    kept: list[ExtensionInfo] = []
    for info in nearby or []:
        info_resolved = _safe_resolved(getattr(info, "path", "") or "")
        if info_resolved is not None and path_within_root(info_resolved, current_resolved):
            continue
        kept.append(info)
    return kept


def _ext_list_cap() -> int:
    """Порог числа расширений, выше которого агент-facing представления списка
    (warnings / response-поле / strategy-текст) ужимаются до top-N по overrides.

    Дефолт 20; ``<=0`` (в т.ч. ``-1``) пробрасывается как «без лимита». Невалидный
    env → дефолт 20. Контракт намеренно отличается от ``_ext_override_detail_budget``
    (там невалид→0): здесь невалид → разумный дефолт, чтобы случайный мусор в env
    не отключал усечение на extreme-extension конфигах. Регулируется RLM_EXT_LIST_CAP."""
    raw = os.environ.get("RLM_EXT_LIST_CAP", "").strip()
    if not raw:
        return 20
    try:
        return int(raw)
    except ValueError:
        return 20


def _build_warnings(
    current: ExtensionInfo,
    nearby_extensions: list[ExtensionInfo],
    nearby_main: ExtensionInfo | None,
) -> list[str]:
    """Build human-readable warnings about extension context."""
    warnings: list[str] = []

    if current.role == ConfigRole.MAIN and nearby_extensions:
        cap = _ext_list_cap()
        n = len(nearby_extensions)
        if cap > 0 and n > cap:
            # Extreme-extension конфиг: поимённый join всех путей раздул бы warning
            # (напр. 155 расш → ~15K символов). Контекст-нейтральная сводка —
            # _build_warnings шарится с sandbox-хелпером detect_extensions(), у
            # которого нет ключа extension_context (F1), поэтому без ссылок на
            # rlm_start-структуру. overrides на момент warning ещё не посчитаны.
            warnings.append(
                f"{n} extensions detected near main config — call detect_extensions() "
                "for the complete list. Extension code can override methods via "
                "&Перед/&После/&Вместо/&ИзменениеИКонтроль (Before/After/Instead/ChangeAndValidate)."
            )
        else:
            ext_list = ", ".join(
                f"{e.name or '?'} ({e.purpose or '?'}, prefix: {e.name_prefix or '—'}, path: {e.path})"
                for e in nearby_extensions
            )
            warnings.append(
                f"Extensions detected near main config: {ext_list}. "
                "Extension code can override methods via annotations "
                "&Перед/&После/&Вместо/&ИзменениеИКонтроль (Before/After/Instead/ChangeAndValidate)."
            )

    elif current.role == ConfigRole.EXTENSION:
        purpose_label = current.purpose or "unknown"
        name_label = current.name or "?"
        warnings.append(
            f"This is an EXTENSION '{name_label}' "
            f"(purpose: {purpose_label}, prefix: {current.name_prefix or '—'}). "
            "Analysis without the main config may be incomplete or misleading."
        )
        if nearby_main:
            warnings.append(f"Main config found nearby: {nearby_main.name or '?'} ({nearby_main.path})")

    return warnings


# ---------------------------------------------------------------------------
# Targeted override scanning
# ---------------------------------------------------------------------------


def find_extension_overrides(
    extension_path: str,
    object_name: str | None = None,
    diagnostics: dict | None = None,
    *,
    main_root: str | None = None,
) -> list[dict]:
    """Find method interception annotations in BSL files of an extension.

    Args:
        extension_path: Root directory of the extension.
        object_name: If specified, only scan modules belonging to this object
            (case-insensitive match on object_name from path parsing).
        diagnostics: Optional mutable mapping populated with scan completeness,
            counters, unreadable files, and directory traversal errors.
        main_root: v1.47.0 — корень основной конфигурации: цель перехвата из формы — обработчик той же пары
            (элемент, событие) её формы; ``None`` — цель не разрешается (``''``).

    Returns:
        List of dicts with keys: annotation, target_method, extension_method,
        module_path, object_name, module_type, line. v1.47.0 — и перехваты из форм расширения
        (``Forms/<Ф>/Ext/Form.xml``, ``CommonForms/<Ф>/Ext/Form.xml``: ``callType`` события формы, элемента
        или действия команды): ``annotation`` — ``Перед``/``После``/``Вместо``, ``module_path`` — модуль формы
        расширения (``…/Ext/Form/Module.bsl``, даже если модуля нет), ``line`` — строка объявления метода
        расширения в нём (``None`` — не найдено или модуль не прочитан: тогда обход неполон), ``target_method``
        — обработчик пары формы основной конфигурации либо ``''``, и ключи ``form_item`` (``''`` — сама форма, у команды — её имя) и ``form_event`` (у команды —
        ``'Action'``). События и команды своих элементов формы расширения (имени нет в ``<BaseForm>``) строк не
        дают: перехватывать им нечего. У строк из аннотаций этих двух ключей нет. EDT-формы не читаются (граница).
    """
    ext_base = Path(extension_path)
    scan_diagnostics = {
        "root": str(ext_base),
        "root_available": ext_base.is_dir(),
        "complete": True,
        "candidate_files": 0,
        "files_scanned": 0,
        "unreadable_files": [],
        "walk_errors": [],
    }
    if diagnostics is not None:
        diagnostics.clear()
        diagnostics.update(scan_diagnostics)
    if not ext_base.is_dir():
        scan_diagnostics["complete"] = False
        if diagnostics is not None:
            diagnostics.update(scan_diagnostics)
        return []

    object_filter = object_name.lower() if object_name else None
    results: list[dict] = []

    def _record_walk_error(error: OSError) -> None:
        scan_diagnostics["complete"] = False
        scan_diagnostics["walk_errors"].append(
            {
                "path": str(getattr(error, "filename", "") or ext_base),
                "error": type(error).__name__,
                "message": str(error),
            }
        )

    for dirpath, dirnames, filenames in os.walk(ext_base, onerror=_record_walk_error):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        for fname in filenames:
            if fname.casefold() == "form.xml" and os.path.basename(dirpath).casefold() == "ext":
                # v1.47.0: форма расширения выгрузки Конфигуратора — перехваты через callType.
                fpath = os.path.join(dirpath, fname)
                rel_path = Path(fpath).relative_to(ext_base).as_posix()
                module_rel = rel_path[: -len(fname)] + "Form/Module.bsl"
                if object_filter:
                    form_info = parse_bsl_path(os.path.join(str(ext_base), module_rel), str(ext_base))
                    if not form_info.object_name or form_info.object_name.lower() != object_filter:
                        continue
                scan_diagnostics["candidate_files"] += 1
                if _scan_form_for_call_types(fpath, rel_path, module_rel, str(ext_base), main_root, results):
                    scan_diagnostics["files_scanned"] += 1
                else:
                    scan_diagnostics["complete"] = False
                    scan_diagnostics["unreadable_files"].append(rel_path)
                continue
            if not fname.casefold().endswith(".bsl"):
                continue

            fpath = os.path.join(dirpath, fname)
            rel_path = Path(fpath).relative_to(ext_base).as_posix()

            # Filter by object_name if specified
            if object_filter:
                bsl_info = parse_bsl_path(fpath, str(ext_base))
                if not bsl_info.object_name:
                    continue
                if bsl_info.object_name.lower() != object_filter:
                    continue

            scan_diagnostics["candidate_files"] += 1
            if _scan_bsl_for_annotations(fpath, rel_path, str(ext_base), results):
                scan_diagnostics["files_scanned"] += 1
            else:
                scan_diagnostics["complete"] = False
                scan_diagnostics["unreadable_files"].append(rel_path)

    scan_diagnostics["unreadable_files"].sort()
    scan_diagnostics["walk_errors"].sort(key=lambda row: (row["path"], row["error"], row["message"]))
    if diagnostics is not None:
        diagnostics.update(scan_diagnostics)
    return results


def _procedure_declaration_lines(module_path: Path) -> dict[str, int]:
    """``{имя процедуры (casefold): строка объявления}`` модуля по маске; модуля нет или не прочитан — ``{}``."""
    try:
        lines = module_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return {}
    out: dict[str, int] = {}
    for i, mline in enumerate(mask_comments_and_strings(lines)):
        pm = _PROC_DEF_RE.match(mline)
        if pm:
            out.setdefault(pm.group(1).casefold(), i + 1)
    return out


def _scan_form_for_call_types(
    fpath: str,
    rel_path: str,
    module_rel: str,
    ext_base: str,
    main_root: str | None,
    results: list[dict],
) -> bool:
    """Перехваты формы расширения CF через ``callType`` (v1.47.0) — строки ``find_extension_overrides``.

    Префильтр по сырым байтам (``callType``): у большинства форм расширения перехватов нет. Своих элементов и
    команд расширения в перехватах нет — их отбрасывает разбор формы (``parse_form_event_handlers``, по
    ``<BaseForm>``). Цель — обработчик той же пары (элемент, событие) формы основной конфигурации по тому же
    относительному пути (``main_root``); нет основной, формы или пары — ``''``. ``False`` — файл формы не прочитан."""
    from rlm_tools_bsl.bsl_xml_parsers import FORM_CALL_TYPE_ANNOTATIONS, parse_form_event_handlers

    try:
        raw = Path(fpath).read_bytes()
    except OSError:
        return False
    if b"callType" not in raw:
        return True
    _own, intercepts = parse_form_event_handlers(raw.decode("utf-8-sig", errors="replace"))
    if not intercepts:
        return True
    base_handlers: dict[tuple[str, str], str] = {}
    if main_root:
        try:
            main_text = Path(main_root, rel_path).read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            main_text = ""
        handlers, _base_intercepts = parse_form_event_handlers(main_text)
        base_handlers = {(item.casefold(), event.casefold()): h for (item, event), h in handlers.items()}
    module_abs = Path(ext_base, module_rel)
    info = parse_bsl_path(str(module_abs), ext_base)
    declarations = _procedure_declaration_lines(module_abs)
    for it in intercepts:
        annotation = FORM_CALL_TYPE_ANNOTATIONS.get(it["call_type"])
        if annotation is None:
            continue
        results.append(
            {
                "annotation": annotation,
                "target_method": base_handlers.get((it["item"].casefold(), it["event"].casefold()), ""),
                "extension_method": it["handler"],
                "module_path": module_rel,
                "object_name": info.object_name or "",
                "module_type": info.module_type or "",
                "line": declarations.get(it["handler"].casefold()),
                "form_item": it["item"],
                "form_event": it["event"],
            }
        )
    return True


def _scan_bsl_for_annotations(
    fpath: str,
    rel_path: str,
    ext_base: str,
    results: list[dict],
) -> bool:
    """Scan a single BSL file for interception annotations."""
    try:
        with open(fpath, encoding="utf-8-sig", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return False

    bsl_info = parse_bsl_path(fpath, ext_base)

    # v1.33.0: ВСЕ решения — по маске. `// &Вместо("X")` не перехват, а на боевых
    # расширениях таких 4 из 803, и каждая приписывала себе следующую живую функцию.
    # Режим keep_string_content=True: имя целевого метода лежит в строковом литерале,
    # полная маска убила бы сам сигнал, и одна строка годится и для детекта, и для
    # извлечения имени.
    masked = mask_comments_and_strings(lines, keep_string_content=True)

    for i, mline in enumerate(masked):
        m = _ANNOTATION_RE.search(mline)
        if m is None:
            continue

        annotation = m.group(1)
        target_method = m.group(2)

        # Имя объявления ищем не в фиксированном окне, а пропуская незначащее:
        # комментарии, пустые строки, директивы препроцессора (#) и компиляции (&).
        # Фиксированное окно в 3 строки оставляло без имени 7% перехватов на боевой
        # конфигурации, когда объявление отделено блоком комментариев.
        extension_method = ""
        for j in range(i + 1, len(masked)):
            stripped = masked[j].strip()
            if not stripped or stripped.startswith(("#", "&")):
                if _ANNOTATION_RE.search(masked[j]):
                    break  # начался следующий перехват — этот остаётся без имени
                continue
            pm = _PROC_DEF_RE.match(masked[j])
            if pm:
                extension_method = pm.group(1)
            break

        results.append(
            {
                "annotation": annotation,
                "target_method": target_method,
                "extension_method": extension_method,
                "module_path": rel_path,
                "object_name": bsl_info.object_name or "",
                "module_type": bsl_info.module_type or "",
                "line": i + 1,
            }
        )
    return True
