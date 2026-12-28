"""Все ответы раздела сразу: в каждом сверяются имена, файлы, поля, списки и числа."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from .flaws import mend
from .lab import LIMITS, Answer, Lab
from .names import FIELDS, WORD
from .narrow import narrow
from .rows import LISTS, PATHS, as_cf, odd, partial, strangers

CUT = re.compile(r"^scanned|(returned|truncated|truncated_by|has_more|offset)$")  # зависит от limit по делу


# Эти списки limit, top и max_results режут, а details_limit - следующие. Остальные полны и в урезанном ответе.
SLICED = {*LISTS, "", "callers", "top", "groups", "standard_objects", "raw_content", "xml_options", "code_options"}
DETAILS = {"matched_objects", "rights_by_object"}


def _room(args: dict[str, Any], at: str, full: int) -> int:
    """Сколько строк из full показывает ответ с такими параметрами."""
    if at in DETAILS:
        return min(full, args.get("details_limit", full))
    if at not in SLICED:
        return full
    return min(max(0, full - args.get("offset", 0)), *(args.get(k, full) for k in ("limit", "top", "max_results")))


def beyond(part: Any, whole: Any, args: dict[str, Any], at: str = "") -> list[str]:
    """Что в урезанном ответе не так, как в полном: каждая запись там есть, и показано их столько, сколько просили."""
    if isinstance(part, dict) and isinstance(whole, list):  # с limit вместо списка приходит словарь с ним
        lost = [f"total: {part['total']}, а строк {len(whole)}"] if part.get("total", len(whole)) != len(whole) else []
        return lost + beyond(next((part[k] for k in LISTS if isinstance(part.get(k), list)), None), whole, args, at)
    if isinstance(part, dict) and isinstance(whole, dict):
        keys = [k for k in part if k in whole and (k in FIELDS or not WORD.fullmatch(k)) and not CUT.search(k)]
        return [x for k in keys for x in beyond(part[k], whole[k], args, k)]
    if isinstance(part, list) and isinstance(whole, list):
        rest, out, room = list(whole), [], _room(args, at, len(whole))
        for x in part:
            near = next((i for i, y in enumerate(rest) if not beyond(x, y, args, at)), None)
            if near is None:
                out.append(f"нет в полном ответе или повтор: {json.dumps(x, ensure_ascii=False)[:200]}")
            else:
                del rest[near]
        if len(part) != room and "max_files" not in args:  # сколько строк в стольких файлах, знает narrow
            out.append(f"{at or 'строк'}: {len(part)}, а должно быть {room} из {len(whole)}")
        return out
    same = part == whole or at == "summary" and str(part).startswith(f"{whole} (")  # «… (showing 1, 3 more)»
    return [] if same else [f"{at}: {str(part)[:100]}, а в полном ответе {str(whole)[:100]}"]


def look(a: Answer, schema: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Что в ответе чужое и что в нём неверно. schema - пределы, которые действуют и без параметра."""
    known = schema.get(a.tool, {}).get("params", {})
    room = {k: int(x["default"]) for k, x in known.items() if k in LIMITS and str(x["default"]).isdigit()}
    if a.stand == "edt":
        b = copy.copy(a)
        b.args = as_cf(a.args)
        b.v = as_cf(mend(a.stand, a.tool, a.v)[0], str(a.args.get("object_ref", "")))
        a = b
    # у этих двух path - каталог: фильтр из вызова и папка расширения
    keys = PATHS[:1] + PATHS[2:] if a.tool in ("count_matches", "detect_extensions") else PATHS
    out: tuple[list[str], list[str]] = [], []
    if a.v is None or a.v == {}:  # ничего не нашлось - это пустой список, а не отсутствие ответа
        if not a.error and a.tool != "read_procedure":  # у него null значит, что метода нет: об этом module.*.тело
            out[1].append(f"вместо ответа {a.raw}")
        return out
    for bad, find in (
        (out[0], lambda: strangers(a.v, keys)),
        (out[1], lambda: odd(a.v, str(a.args.get("path", "")), "top" in a.args) + partial(a) + narrow(a, room)),
    ):
        try:
            bad += find()
        except (AttributeError, IndexError, KeyError, StopIteration, TypeError, ValueError) as exc:
            # поле пропало или сменило вид: это сбой помощника, а не сканера
            bad.append(f"ответ не разобрать: {type(exc).__name__}: {exc}")
    return out


def known_names(lab: Lab) -> None:
    """Все ответы раздела сразу: чужие имена и неверные поля, списки, числа. У проекта EDT проверки свои."""
    found: dict[str, list[list[tuple[Answer, str]]]] = {}
    for a in list(lab.calls.values()):
        if a.stand in ("cf", "cf-live", "edt"):  # и отказ с пояснениями тоже
            near = found.setdefault("edt." * (a.stand == "edt") + a.tool, [[], []])
            for bad, x in zip(near, look(a, lab.schema)):
                bad += [(a, i) for i in x]
            # наименьший limit по умолчанию - 30: с большим ответ не короче обычного
            cut = [k for k in LIMITS if k in a.args and (k.endswith("offset") or a.args[k] < 30)]
            if cut and not a.error:
                full = lab.call(a.tool, {k: x for k, x in a.args.items() if k not in cut}, a.stand)
                near[1] += [(a, i) for i in ([] if full.error else beyond(a.v, full.v, a.args))]
    for name, both in sorted(found.items()):
        tool = name.removeprefix("edt.")
        for kind, title, cause, want, bad in (
            (
                "names",
                "только объекты, файлы и строки эталона",
                "stranger",
                "каждое имя и файл есть в эталоне",
                both[0],
            ),
            ("rows", "поля, списки и числа верны", "row-odd", "всё как в эталоне, без повторов и лишнего", both[1]),
        ):
            lab.add(
                f"{kind}.{name}",
                f"{tool}: в ответах {title}" + " (проект EDT)" * (name != tool),
                not bad,
                tool=tool,
                sev="crit",
                cause=cause,
                call=bad[0][0] if bad else None,
                expected=want,
                actual="; ".join(list(dict.fromkeys(x for _, x in bad))[:12]),
            )
