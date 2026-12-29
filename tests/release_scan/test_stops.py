"""Что останавливает выпуск, а что нет. Сервер и сеть не нужны."""

from __future__ import annotations

import ast
import contextlib
import copy
import http.client
import io
import json
import re
import subprocess
import sqlite3
import sys
import tarfile
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import scan  # noqa: E402
from rlmmap import (  # noqa: E402
    checks,
    effects,
    flaws,
    index_checks,
    lab as lab_module,
    model,
    names,
    narrow,
    refs,
    release,
    report,
    rows,
    server,
    server_checks,
    stands,
    sweep,
)
from rlmmap.lab import Answer, Lab, fields, norm, plain, shape, unread  # noqa: E402
from rlmmap.server import Down, Server, clean_env, command  # noqa: E402
from rlmmap.whole import ALIKE, INFO, ORDER, OVERRIDE, PROFILE, RIGHTS, WHOLE, _part, _profile, same, whole  # noqa: E402

HOME = Path.home()  # tests/conftest.py подменяет её на время каждого теста
# В Windows python из venv - посредник: он держит вывод программы открытым и после её завершения.
PYTHON = getattr(sys, "_base_executable", None) or sys.executable
CRASH: dict[str, Any] = {"status": "fail", "cause": "scanner-crash", "actual": "AttributeError"}


def check(cid: str, status: str = "pass", **kw: Any) -> dict:
    head = {"id": cid, "title": cid, "status": status, "tool": None, "param": None, "area": "answer"}
    return {**head, "sev": "major", "cause": cid, "actual": "", **kw}


SELF = ("scanner.damage", "scanner.effects")  # самопроверки сканера


def blind(cid: str, status: str = "fail") -> dict:
    return check(cid, status, cause="scanner", area="source", actual="порча не замечена")


def rep(version: str, *found: dict) -> dict:
    params = {p: {"type": "string", "description": "", "enum": []} for p in ("q", "tz")}
    schema = {"t": {"description": "", "required": ["q"], "params": params}}
    answer = {"tool": "t", "args": {}, "stand": "cf", "answer": "{}"}
    head = {"version": version, "calls": 1, "seconds": 1, "schema": schema, "answers": {"cf t()": answer}}
    head["fields"] = {"t": {"cf t()": ["rows", "rows[].line", "rows[].path"]}}
    head |= {"answered": ["cf t()"], "refused": {}, "blank": {}, "used": {}, "bare": {}, "took": {}, "static": {}}
    return {**head, "checks": [check("server.alive"), *found]}


# Чем может оказаться файл прошлого отчёта. С пустотой сошёлся бы любой ответ, поэтому ни один вид не годится.
UNFIT: dict[str, Any] = {x: x for x in ("", "{}", "null", "[]", '""', "0", "true", '{"checks": [', '{"a": 1}')}
UNFIT |= {f"{k} = {x!r}": json.dumps({**rep("1.0.0"), k: x}) for k in ("checks", "schema") for x in ([], {}, None, 1)}
UNFIT |= {
    f"{k} = {x!r}": json.dumps({**rep("1.0.0"), k: x})
    for k in ("answers", "answered", "fields")
    for x in ([], {}, None)
}
UNFIT |= {f"version = {x!r}": json.dumps({**rep("1.0.0"), "version": x}) for x in ("", None)}
UNFIT |= {"checks без id": json.dumps({**rep("1.0.0"), "checks": [{}]})}
UNFIT |= {f"{k} без полей": json.dumps({**rep("1.0.0"), k: {"t": x}}) for k in ("answers", "schema") for x in ([], {})}
UNFIT |= {"fields - список": json.dumps({**rep("1.0.0"), "fields": {"t": ["rows"]}})}


def twice(first: dict, second: dict, old: dict) -> tuple[set[str], set[str]]:
    """Два прогона против прошлой версии: (что останавливает выпуск, что названо нестабильным)."""
    first = copy.deepcopy(first)
    report.confirm(first, copy.deepcopy(second), old)
    odd = {c["id"] for c in first["checks"] if c.get("flaky")} | {x["id"] for x in first["unstable"]}
    return set(verdict(first, old)[1]), odd


def verdict(new: dict, old: dict | None, accept: tuple = ()) -> tuple[list[str], dict[str, str]]:
    return scan.stops(new, old, report.compare(new, old) if old else None, list(accept))


class Stops(unittest.TestCase):
    def setUp(self) -> None:
        self.old = rep("1.0.0", check("a"), check("b"), check("t.tz.type", tool="t", param="tz"))
        self.new = copy.deepcopy(self.old)
        self.new["version"] = "1.1.0-local"

    def why(self, *accept: dict) -> dict[str, str]:
        return verdict(self.new, self.old, accept)[1]

    def drop(self, cid: str) -> None:
        self.new["checks"] = [c for c in self.new["checks"] if c["id"] != cid]

    def test_same(self) -> None:
        self.assertEqual(self.why(), {})

    def test_regressed(self) -> None:
        self.new["checks"][1]["status"] = "fail"
        self.assertEqual(set(self.why()), {"a"})

    def test_old_failure_does_not_stop(self) -> None:
        for r in (self.old, self.new):
            r["checks"][1]["status"] = "fail"
        self.assertEqual(self.why(), {})

    def test_vanished(self) -> None:
        self.drop("b")
        self.assertEqual(set(self.why()), {"b"})

    def test_skipped_is_not_passed(self) -> None:
        self.new["checks"][2]["status"] = "skip"
        self.new["checks"].append(check("новая", "skip"))
        self.assertEqual(self.why(), {"b": "проверка раньше проходила, а теперь не выполнилась"})

    def test_param_gone_is_named_once(self) -> None:
        del self.new["schema"]["t"]["params"]["tz"]
        self.drop("t.tz.type")
        self.assertEqual(set(self.why()), {"schema.t.tz"})

    def test_lost_value_hides_no_other_param(self) -> None:
        """Без одного значения обязательного параметра инструмент работает: проверка другого параметра не исчезает."""
        for r, some in ((self.old, ["a", "b"]), (self.new, ["a"])):
            r["schema"]["t"]["params"]["q"]["enum"] = some
        self.drop("t.tz.type")
        self.assertEqual(set(self.why()), {"schema.t.q", "t.tz.type"})

    def test_tool_gone_is_named_once(self) -> None:
        self.new["schema"] = {}
        self.drop("t.tz.type")
        self.assertEqual(set(self.why()), {"schema.t"})

    def test_type_and_required(self) -> None:
        self.new["schema"]["t"]["params"]["tz"]["type"] = "integer"
        self.new["schema"]["t"]["required"].append("tz")
        self.assertEqual(self.why(), {"schema.t.tz": "изменилось: тип; стал обязательным"})

    def test_requirement_lifted_does_not_stop(self) -> None:
        self.old["checks"].append(check("t.q.required", tool="t", param="q"))
        self.new["schema"]["t"]["required"] = []
        self.assertEqual(self.why(), {})

    def test_new_optional_param_does_not_stop(self) -> None:
        self.new["schema"]["t"]["params"]["extra"] = {"type": "string", "description": "", "enum": []}
        self.assertEqual(self.why(), {})

    def test_enum(self) -> None:
        was, now = (r["schema"]["t"]["params"]["tz"] for r in (self.old, self.new))
        was["enum"], now["enum"] = ["a", "b"], ["a", "b", "c"]
        self.assertEqual(self.why(), {}, "новое значение никому не мешает")
        now["enum"] = ["a"]
        self.assertEqual(self.why(), {"schema.t.tz": "больше не принимает: b"})
        was["enum"], now["enum"] = [], ["a", "b"]
        self.assertEqual(self.why(), {}, "чужое значение могли отклонять и раньше")
        self.assertIn(
            "t.tz: появился список значений: a, b", report.summary(self.new, report.compare(self.new, self.old))
        )
        self.old["took"] = {"t.tz": ["a", "в"]}
        self.assertEqual(self.why(), {"schema.t.tz": "больше не принимает: в"}, "прошлая версия это значение приняла")
        now["enum"].append(report.LIKE + "^[а-я]$")
        self.assertEqual(self.why(), {})
        was["enum"], now["enum"] = ["a"], []
        self.assertEqual(self.why(), {}, "теперь подходит любая строка")

    def test_type_of_a_param(self) -> None:
        """Тип стал шире - вызовы работают, стал уже - часть перестанет."""
        text, some = {"type": "string"}, {"type": "array", "items": {"type": "string"}}
        for was, now, stop in (
            (text, {"anyOf": [text, some, {"type": "null"}]}, False),
            ({"anyOf": [text, some]}, text, True),
            ({"anyOf": [some, text]}, {"anyOf": [text, some]}, False),
            ({"type": "integer"}, {"type": "number"}, False),
            (some, {"type": "array"}, False),
            ({"type": "array"}, some, True),
            (text, {}, False),
            ({"type": ["string", "null"], "enum": ["a"]}, {"oneOf": [{"const": "a"}, {"const": None}]}, False),
        ):
            for r, s in ((self.old, was), (self.new, now)):
                r["schema"]["t"]["params"]["tz"].update(type=report.kind(s), enum=report.enum(s))
            with self.subTest(was=was, now=now):
                self.assertEqual(self.why(), {"schema.t.tz": "изменилось: тип"} if stop else {})

    def test_enum_inside(self) -> None:
        """Список виден и в ветвях anyOf, и по ссылке. Если хоть одна ветвь берёт любую строку, списка нет."""
        some, text, null = {"type": "string", "enum": ["a", "b"]}, {"type": "string"}, {"type": "null"}
        link = {"$ref": "#/$defs/more"}
        for s, want in (
            ({"anyOf": [some, null]}, ["a", "b"]),
            ({"anyOf": [some, link]}, ["a", "b", "c"]),
            ({**link, "default": "c"}, ["c"]),
            ({"allOf": [link], "default": "c"}, ["c"]),
            ({"oneOf": [{"const": "a"}, {"const": "b"}, null]}, ["a", "b"]),
            ({"type": "array", "items": link}, ["c"]),
            ({"anyOf": [some, text]}, []),
            ({"anyOf": [some, {"type": "array", "items": text}]}, []),
            ({"type": "string", "pattern": "^#"}, []),
            ({"type": "integer"}, []),
            (text, []),
            ({}, []),
        ):
            with self.subTest(s):
                self.assertEqual(report.enum(plain(s, {"more": {"enum": ["c"]}})), want)

    def test_accepted_values(self) -> None:
        """С новым списком сверяются значения из удачных вызовов. Заведомо негодное среди них не нужно."""
        lab = Lab([])
        fake = mock.Mock(alive=lambda: False)
        fake.tool = lambda _, args: (False, '{"error": "нет"}' if args.get("effort") == "max" else "{}")
        server_checks.tools(lab, fake, "дом")
        self.assertEqual(lab.took["rlm_start.effort"], {"auto", "low", "medium", "high"})
        self.assertIn("код", lab.took["rlm_start.domains"])
        self.assertIn("<каталог>", lab.took["rlm_start.path"])

    def test_refusal_flag_agrees_with_the_answer(self) -> None:
        """isError у верного ответа и error рядом с данными - сбой. Сам отказ и просьба о пароле - нет."""
        for bad, text, want in (
            (False, "{}", "pass"),
            (False, '{"error": null}', "pass"),
            (True, '{"approval_required": true}', "pass"),
            (True, "{}", "fail"),
            (True, '{"stdout": "1"}', "fail"),
            (True, '{"error": "нет"}', "fail"),
            (False, '{"stdout": "1", "error": "нет"}', "fail"),
        ):
            with self.subTest(bad=bad, text=text):
                lab = Lab([])
                server_checks.tools(lab, mock.Mock(alive=lambda: False, tool=lambda *_, r=(bad, text): r), "дом")
                self.assertEqual({c["id"]: c["status"] for c in lab.checks}["server.flag"], want)
                self.assertEqual(bool(lab.fields), want == "pass" and not bad)
        s = server.Session.__new__(server.Session)
        s.id = "1"
        for bad, text, want in ((True, '{"stdout": "1"}', True), (False, '{"stdout": "1"}', False), (False, "", True)):
            s.s = mock.Mock(tool=lambda *_, r=(bad, text): r)
            self.assertEqual(bool(s.run("1").get("error")), want, text)

    def test_accepted_change_hides_only_its_own_refusals(self) -> None:
        """Параметр убран намеренно. Отказ с ним - следствие, а отказ или пустота без него - другая поломка."""
        plain, given = "cf t(q='1')", "cf t(q='1', tz='a')"
        self.old["answered"] = [plain, given]
        full = copy.deepcopy(self.new["schema"])
        for name, schema, refused, blank, want in (
            ("tz", {"params": {"q": full["t"]["params"]["q"]}}, [given], [], set()),
            ("tz", {"params": {"q": full["t"]["params"]["q"]}}, [given, plain], [], {plain}),
            ("tz", {"params": {"q": full["t"]["params"]["q"]}}, [given], [plain], {plain}),
            ("tz", {"required": ["q", "tz"]}, [plain], [], set()),
            ("tz", {"required": ["q", "tz"]}, [plain, given], [], {given}),
            ("", None, [plain, given], [], set()),
        ):
            self.new["schema"] = {"t": {**full["t"], **schema}} if schema else {}
            self.new["refused"], self.new["blank"] = dict.fromkeys(refused, "сбой"), dict.fromkeys(blank, "[]")
            entry = {"id": f"schema.t.{name}".rstrip("."), "baseline": "1.0.0", "reason": "так надо"}
            with self.subTest(schema, refused=refused, blank=blank):
                self.assertEqual(set(self.why(entry)), {f"call.{k}" for k in want})
                self.assertEqual(set(self.new["verdict"]["accepted"]), {entry["id"]})

    def test_field_gone(self) -> None:
        for left, want in (
            ({"cf t()": ["rows", "rows[].path"]}, {"field.t.rows[].line"}),
            ({"cf t()": ["items"]}, {"field.t.rows"}),
            ({"cf t()": []}, {"field.t.rows"}),
            ({}, set()),  # отказ - дело отдельной проверки
        ):
            self.new["fields"]["t"] = left
            with self.subTest(left):
                self.assertEqual(set(self.why()), want)

    def test_field_moved_to_another_answer(self) -> None:
        for before, after, want in (
            ((["a"], []), ([], ["a"]), set()),
            (([], ["a"]), (["a"], []), set()),
            ((["a"], None), (None, ["a"]), set()),
            ((["a"], []), ([], []), {"field.t.a"}),
        ):
            for r, values in ((self.old, before), (self.new, after)):
                r["fields"]["t"] = {f"cf t({n})": f for n, f in enumerate(values) if f is not None}
            with self.subTest(before=before, after=after):
                self.assertEqual(set(self.why()), want)

    def test_check_broken_by_answer(self) -> None:
        self.new["checks"].append(check("scanner.crash.f.g.1", **CRASH))
        self.assertEqual(set(self.why()), {"scanner.crash.f.g.1"})
        self.assertEqual(verdict(self.new, None), ([], {}), "сравнить не с чем: сломаться она могла и раньше")
        self.old["checks"].append(check("scanner.crash.f.g.1", **CRASH))
        self.assertEqual(self.why(), {}, "сломана и на прошлой версии: дело в сканере")

    def test_source_does_not_stop(self) -> None:
        self.old["checks"] += [check("doc", area="source"), check("gone", area="source")]
        self.new["checks"] += [
            check("doc", "fail", area="source"),
            check("scanner.crash.f.g.1", **CRASH, area="source"),
        ]
        self.assertEqual(self.why(), {})

    def test_accepted(self) -> None:
        del self.new["schema"]["t"]["params"]["tz"]
        self.drop("t.tz.type")
        entry = {"id": "schema.t.tz", "baseline": "1.0.0", "reason": "не нужен"}
        self.assertEqual(self.why(entry), {})
        self.assertEqual(self.new["verdict"]["accepted"], {"schema.t.tz": "не нужен"})
        self.assertEqual(set(self.why({**entry, "baseline": "0.9.0"})), {"schema.t.tz"}, "запись для другой версии")

    def test_refusal_instead_of_an_answer(self) -> None:
        """Вызов нужен был только для сравнения, и своей проверки у него нет. Верный отказ принимает его проверка."""
        lab, call = Lab([]), {"q": "Прямо"}
        for raw, accepted, want in (
            ("[1]", False, set()),
            ("!сбой", False, {"call.cf t(q='Прямо')"}),
            ("!сбой", True, set()),
        ):
            with self.subTest(raw, accepted=accepted):
                lab.calls = {"cf t(q='Прямо')": (a := Answer("t", call, "cf", raw))}
                lab.checks = []
                lab.add("a", "Отказ назван", accepted, call=a)
                new = report.build(lab, {}, "1.1.0", "", "", 1)
                old = {**new, "answered": ["cf t(q='Прямо')"], "refused": {}, "checks": [check("a", "fail")]}
                self.assertEqual({x["id"] for x in report.compare(new, old)["refused"]}, want)
                self.assertEqual(set(verdict(new, old)[1]), want)

    def test_emptied_answer(self) -> None:
        """Ответ был, а теперь пуст: это такая же потеря, как отказ. Верную пустоту принимает своя проверка."""
        lab, call = Lab([]), {"q": "Прямо"}
        stop = {"call.cf t(q='Прямо')"}
        for was, now, right, want in (
            ("[1]", "[]", False, stop),
            ("[1]", "null", False, stop),
            ('{"rows": [1], "_meta": {"a": 1}}', "{}", False, stop),
            ('{"rows": [1], "_meta": {"a": 1}}', '{"rows": [], "_meta": {"a": 1}}', False, stop),
            ("[1]", "[]", True, set()),
            ("[1]", "[2]", False, set()),
            ('{"rows": []}', '{"rows": []}', False, set()),
            ("[]", "[]", False, set()),
            ("[]", "!ValueError: сбой", False, stop),
            ("[]", "!ValueError: метода 'Прямо' нет", False, set()),
            ("null", "!ValueError: сбой", False, set()),
        ):
            with self.subTest(was=was, now=now, right=right):
                pair = []
                for raw in (was, now):
                    lab.calls, lab.checks = {"cf t(q='Прямо')": (a := Answer("t", call, "cf", raw))}, []
                    lab.fields = {
                        "t": {"cf t()": {"rows", "rows[]", "_meta", "_meta.a", "[]"}}
                    }  # поля есть в другом ответе
                    lab.fields["t"] |= {} if a.error else {"cf t(q='Прямо')": set(shape(a.v))}
                    lab.add("a", "Пусто верно", right, call=a, blank=right)
                    pair.append(report.build(lab, {}, "1.1.0", "", "", 1))
                self.assertEqual({x["id"] for x in report.compare(pair[1], pair[0])["refused"]}, want)
                self.assertEqual(set(verdict(pair[1], pair[0])[1]), want)
        old, new = rep("1.0.0"), {**rep("1.1.0"), "blank": {"cf t()": "[]"}, "answered": []}
        self.assertEqual(twice(new, new, old)[0], {"call.cf t()"})
        self.assertEqual(twice(new, rep("1.1.0"), old)[0], set(), "пусто в одном прогоне из двух")

    def test_server_did_not_start_is_named_alone(self) -> None:
        self.old["checks"].append(check("server.start"))
        self.new.update(schema={}, checks=[check("server.start", "fail")])
        self.assertEqual(verdict(self.new, self.old), (["server.start"], {}))

    def test_both_versions_crashed(self) -> None:
        """Прошлая версия упала так же: сборка всё равно не проверена, публиковать её нельзя."""
        for cid in report.SERVER:
            old, new = (rep(v, check(cid, "fail")) for v in ("1.0.0", "1.1.0"))
            with self.subTest(cid):
                self.assertIn(cid, verdict(new, old)[0])


class TwoRuns(unittest.TestCase):
    def test_flaky_is_marked_and_not_fixed(self) -> None:
        old = rep("1.0.0", check("a"), check("b", "fail"))
        one, two = rep("1.1.0", check("a", "fail"), check("b", "fail")), rep("1.1.0", check("a"), check("b"))
        report.confirm(one, two)
        self.assertEqual({c["id"] for c in one["checks"] if c.get("flaky")}, {"a", "b"})
        diff = report.compare(one, old)
        self.assertEqual((diff["regressed"], diff["fixed"]), ([], []))

    def test_skip_does_not_excuse(self) -> None:
        one, two = rep("1.1.0", check("a", "fail")), rep("1.1.0", check("a", "skip"))
        report.confirm(one, two)
        self.assertEqual({c["id"]: c["status"] for c in one["checks"]}["a"], "fail")

    def test_skipped_then_failed(self) -> None:
        old = rep("1.0.0", check("a"), check("b"))
        one = rep("1.1.0", check("a", "fail"), check("b", "skip"))
        report.confirm(one, rep("1.1.0", check("a"), check("b", "fail")))
        self.assertEqual(set(verdict(one, old)[1]), {"b"}, "шаг не прошёл ни в одном прогоне")

    def test_skipped_twice_stops_and_skipped_once_does_not(self) -> None:
        old, fine, skipped = rep("1.0.0", check("a")), rep("1.1.0", check("a")), rep("1.1.0", check("a", "skip"))
        self.assertEqual(twice(skipped, skipped, old), ({"a"}, set()))
        self.assertEqual(twice(skipped, fine, old), (set(), {"a"}))
        self.assertEqual(twice(fine, skipped, old), (set(), {"a"}))
        gone = rep("1.1.0")
        self.assertEqual(twice(gone, skipped, old), ({"a"}, set()))
        self.assertEqual(twice(gone, fine, old), (set(), {"a"}))

    def test_schema_is_confirmed_by_second_run(self) -> None:
        old = rep("1.0.0")
        old["schema"]["t"]["params"]["tz"]["enum"] = ["a", "b"]

        def gone(s: dict) -> None:
            del s["t"]["params"]["tz"]

        def retyped(s: dict) -> None:
            s["t"]["params"]["tz"]["type"] = "integer"

        def required(s: dict) -> None:
            s["t"]["required"].append("tz")

        def narrowed(s: dict) -> None:
            s["t"]["params"]["tz"]["enum"] = ["a"]

        def added(s: dict) -> None:
            s["t"]["params"]["extra"] = {"type": "string", "description": "", "enum": []}
            s["t"]["required"].append("extra")

        def other(s: dict) -> None:
            s["t"]["params"]["tz"]["enum"] = ["b"]

        for spoil, cid in (
            (gone, "schema.t.tz"),
            (retyped, "schema.t.tz"),
            (required, "schema.t.tz"),
            (narrowed, "schema.t.tz"),
            (added, "schema.t.extra"),
            (dict.clear, "schema.t"),
        ):
            fine, bad = copy.deepcopy(old), copy.deepcopy(old)
            spoil(bad["schema"])
            with self.subTest(spoil.__name__):
                self.assertEqual(twice(bad, bad, old), ({cid}, set()))
                self.assertEqual(twice(bad, fine, old), (set(), {cid}))
                self.assertEqual(twice(fine, bad, old), (set(), {cid}))
        # каждая помеха только в одном прогоне, параметр один и тот же
        for one, two in ((retyped, required), (narrowed, other), (required, gone)):
            first, second = copy.deepcopy(old), copy.deepcopy(old)
            one(first["schema"])
            two(second["schema"])
            with self.subTest(one=one.__name__, two=two.__name__):
                self.assertEqual(twice(first, second, old), (set(), {"schema.t.tz"}))

    def test_corrected_signature_is_not_a_loss(self) -> None:
        """Подпись помощника называла параметр неверно (doc), вызов шёл с верным именем (document). Подпись исправили."""
        old = {**rep("1.0.0"), "used": {"t": ["document", "q"]}}
        old["schema"]["t"]["params"]["doc"] = old["schema"]["t"]["params"].pop("tz")
        new = rep("1.1.0")
        new["schema"]["t"]["params"]["document"] = new["schema"]["t"]["params"].pop("tz")
        new["schema"]["t"]["required"].append("document")
        self.assertEqual(verdict(new, old)[1], {})
        old["used"]["t"] = ["doc", "q"]  # а этот вызов работал
        self.assertEqual(set(verdict(new, old)[1]), {"schema.t.doc", "schema.t.document"})
        tool = [{**r, "schema": {"rlm_t": r["schema"]["t"]}, "used": {"rlm_t": ["document", "q"]}} for r in (new, old)]
        self.assertIn("schema.rlm_t.doc", verdict(*tool)[1], "схема самого инструмента - не текст")

    def test_call_confirms_the_signature(self) -> None:
        """Тип и обязательность помощника взяты из текста подписи: limit=500 → limit=None и name='' → name. Останавливает
        это выпуск, если вызов с параметром или без него раньше получался, а теперь ни разу."""
        old = {**rep("1.0.0"), "used": {"t": ["q", "tz"]}, "bare": {"t": ["tz"]}}
        new = {**copy.deepcopy(old), "version": "1.1.0"}
        new["schema"]["t"]["params"]["tz"]["type"] = "integer"
        new["schema"]["t"]["required"].append("tz")
        self.assertEqual(verdict(new, old)[1], {})
        self.assertEqual(verdict({**new, "used": {"t": ["q"]}}, old)[1], {"schema.t.tz": "изменилось: тип"})
        self.assertEqual(verdict({**new, "bare": {}}, old)[1], {"schema.t.tz": "стал обязательным"})

    def test_field_lost_once_is_named(self) -> None:
        old, fine, bad = rep("1.0.0"), rep("1.1.0"), rep("1.1.0")
        bad["fields"]["t"]["cf t()"] = ["rows", "rows[].path"]
        self.assertEqual(twice(bad, bad, old), ({"field.t.rows[].line"}, set()))
        self.assertEqual(twice(bad, fine, old), (set(), {"field.t.rows[].line"}))
        self.assertEqual(twice(fine, bad, old), (set(), {"field.t.rows[].line"}))

    def test_crash_of_separate_process_stays(self) -> None:
        """Отдельный процесс упал в одном прогоне из двух: повтором это не снимается."""
        old, fine = rep("1.0.0", check("http.alive")), rep("1.1.0", check("http.alive"))
        bad = rep("1.1.0", check("http.alive", "fail", crash=True))
        for first, second in ((bad, fine), (fine, bad)):
            self.assertEqual(twice(first, second, old), ({"http.alive"}, set()))
        self.assertEqual(twice(bad, bad, rep("1.0.0", check("http.alive", "fail"))), (set(), set()), "было и раньше")

    def test_answer_failed_once_takes_fields_from_second_run(self) -> None:
        for first, second, want in (
            ({}, {"k": ["a"]}, ["a"]),
            ({"k": ["a"]}, {"k": ["b"]}, ["a", "b"]),
            ({}, {}, None),
        ):
            one, two = rep("1.1.0"), rep("1.1.0")
            one["fields"]["t"], two["fields"]["t"] = first, second
            report.confirm(one, two)
            self.assertEqual(one["fields"]["t"].get("k"), want)

    def test_broken_once_takes_checks_from_second_run(self) -> None:
        old = rep("1.0.0", check("a"), check("b"))
        one = rep("1.1.0", check("scanner.crash.f.g.1", **CRASH))
        report.confirm(one, rep("1.1.0", check("a"), check("b")))
        self.assertEqual(verdict(one, old)[1], {})

    def test_once_broken_in_the_previous_release(self) -> None:
        """Сбой проверки в одном из прогонов прошлой версии: в новой его нет, и это не потеря."""
        old = rep("1.0.0", check("a"), check("scanner.crash.f.g.1", **CRASH))
        report.confirm(old, rep("1.0.0", check("a")))
        self.assertEqual(old["checks"][-1]["status"], "pass")
        self.assertEqual(verdict(rep("1.1.0", check("a")), old)[1], {})
        self.assertEqual(set(verdict(rep("1.1.0"), old)[1]), {"a"})

    def test_broken_twice_at_different_lines(self) -> None:
        old, first = rep("1.0.0", check("a")), "scanner.crash.f.norm.1"
        for second, want in (("scanner.crash.f.settle.2", {first}), ("scanner.crash.g.norm.1", set())):
            one = rep("1.1.0", check("a"), check(first, **CRASH))
            report.confirm(one, rep("1.1.0", check("a"), check(second, **CRASH)))
            with self.subTest(second):
                self.assertEqual(set(verdict(one, old)[1]), want)

    def test_server_crash_stays(self) -> None:
        old, full, cut = rep("1.0.0", check("a")), rep("1.1.0", check("a")), rep("1.1.0")
        cut["checks"][0]["status"] = "fail"
        report.crashed(full, cut)
        self.assertEqual(verdict(full, old), (["server.alive"], {}))

    def test_cut_report_is_noticed(self) -> None:
        fine = rep("1.0.0", check("a", "fail"), check("scanner.crash.f.g.1", **CRASH, area="source"))
        self.assertEqual(report.cut(fine), [])
        for c in (check("server.start", "fail"), check("scanner.crash.f.g.1", **CRASH), *map(blind, SELF)):
            self.assertEqual(report.cut(rep("1.0.0", c)), [c["title"]])

    def test_pass_of_a_blind_run_lifts_nothing(self) -> None:
        """В одном из прогонов не прошла самопроверка сканера: его «прошло» сбой другого прогона не снимает."""
        old, good = rep("1.0.0", check("a")), blind(SELF[0], "pass")
        saw, missed = rep("1.1.0", check("a", "fail"), good), rep("1.1.0", check("a"), blind(SELF[0]))
        for first, second in ((saw, missed), (missed, saw)):
            with self.subTest(first["checks"][1]["status"]):
                self.assertEqual(twice(first, second, old)[0], {"a"})

    def test_repeat_did_not_reach_the_broken_check(self) -> None:
        """Проверка сломалась, а во втором прогоне её раздел не выполнялся: повтор ничего не доказал."""
        old, one = rep("1.0.0", check("a")), rep("1.1.0", check("a"), check("scanner.crash.f.g.1", **CRASH))
        self.assertEqual(twice(one, rep("1.1.0", check("a")), old)[0], set())
        self.assertEqual(
            twice(one, rep("1.1.0", check("a"), check("session.ext", "fail")), old)[0], {one["checks"][-1]["id"]}
        )

    def test_summary_names_every_reason(self) -> None:
        old = rep("1.0.0", check("a", tool="t"), check("b"), check("c"))
        new = rep("1.1.0", check("a", "fail", tool="t"), check("c", flaky=True))
        new["unstable"] = [{"id": "schema.t.q", "what": "параметр убран"}]
        diff = report.compare(new, old)
        scan.stops(new, old, diff, [{"id": "b", "baseline": "1.0.0", "reason": "убрана"}])
        text = report.summary(new, diff)
        for part in (
            "отвалилось  t: 1",
            "Принято намеренно  b: убрана",
            "только в одном прогоне из двух: 1. c",
            "в одном прогоне из двух  schema.t.q: параметр убран",
        ):
            self.assertIn(part, text)
        scan.stops(new, old, diff, [])
        self.assertIn("  b: проверка раньше проходила", report.summary(new, diff))

    def test_summary_names_every_stopping_check(self) -> None:
        """В сводке id каждой проверки, из-за которой остановлен выпуск, и первая строка причины."""
        ids = [f"c{n}" for n in range(30)]
        old = rep("1.0.0", *(check(i, tool="t") for i in ids), check("server.start"))
        new = rep(
            "1.1.0", *(check(i, "fail", tool="t", actual=f"вместо {i}\nдругое") for i in ids), check("server.start")
        )
        diff = report.compare(new, old)
        scan.stops(new, old, diff, [])
        for i in ids:
            self.assertIn(f"  {i}: работало и перестало. Получено: вместо {i}\n", report.summary(new, diff))
        fallen = rep("1.1.0", check("server.start", "fail", actual="Down: код 1\nследы"))
        scan.stops(fallen, old, diff := report.compare(fallen, old), [])
        self.assertIn("сервер упал  server.start: Down: код 1.", report.summary(fallen, diff))


class Codes(unittest.TestCase):
    """Код возврата целиком: прогоны подменены готовыми отчётами."""

    def code(self, runs: list[dict], base: Any, *argv: str) -> int:
        out = io.TextIOWrapper(io.BytesIO())
        with contextlib.ExitStack() as s:
            s.enter_context(mock.patch.object(sys, "argv", ["scan.py", "--release", "1.1.0", *argv]))
            s.enter_context(mock.patch.object(scan.signal, "signal"))
            s.enter_context(mock.patch.object(release, "get", return_value=Path()))
            s.enter_context(mock.patch.object(release, "source", return_value=None))
            s.enter_context(mock.patch.object(scan, "scan", side_effect=runs))
            s.enter_context(mock.patch.object(scan, "previous", side_effect=base if callable(base) else [base]))
            self.saved = s.enter_context(mock.patch.object(scan, "save", return_value=[]))
            s.enter_context(mock.patch.object(Path, "mkdir"))
            s.enter_context(mock.patch.object(sys, "stdout", out))
            s.enter_context(mock.patch.object(sys, "stderr", out))
            return scan.main()

    def test_every_code(self) -> None:
        fine, bad = rep("1.1.0", check("a")), rep("1.1.0", check("a", "fail"))
        fallen = rep("1.1.0", check("server.start", "fail"))
        old = rep("1.0.0", check("a"))
        for name, runs, base, want in (
            ("всё в порядке", [fine], old, 0),
            ("отвалилось дважды", [bad, bad], old, 1),
            ("отвалилось один раз", [bad, fine], old, 0),
            ("не выполнилась ни разу", [rep("1.1.0", check("a", "skip"))] * 2, old, 1),
            ("не выполнилась один раз", [rep("1.1.0", check("a", "skip")), fine], old, 0),
            ("упал один раз", [fallen, fine], old, 2),
            ("упал без прошлой версии", [fallen, fallen], release.Unavailable("нет сети"), 2),
            ("прошлой версии нет", [bad], release.Unavailable("нет сети"), 3),
            ("отчёт прошлой версии оборван", [fine], rep("1.0.0", check("a"), check("server.start", "fail")), 3),
            *((f"{i} у новой версии", [rep("1.1.0", blind(i))] * 2, rep("1.0.0", blind(i, "pass")), 3) for i in SELF),
            *((f"{i} у прошлой версии", [rep("1.1.0", blind(i, "pass"))], rep("1.0.0", blind(i)), 3) for i in SELF),
        ):
            with self.subTest(name):
                self.assertEqual(self.code([copy.deepcopy(r) for r in runs], copy.deepcopy(base)), want)

    def test_unfit_baseline(self) -> None:
        """Файл из --baseline не отчёт: код 3 и причина. Сохранённый отчёт такого вида - повод прогнать версию заново."""
        real, fine = scan.previous, rep("1.1.0", check("a"))
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "report.json"
            for name, text in {**UNFIT, "отчёт": json.dumps(rep("1.0.0", check("a")))}.items():
                file.write_text(text, encoding="utf-8")
                with self.subTest(name):
                    base = lambda *a: real(*a)  # noqa: E731, B023
                    want = 0 if name == "отчёт" else 3
                    self.assertEqual(self.code([copy.deepcopy(fine)], base, "--baseline", str(file)), want)
                    gaps = self.saved.call_args.args[0]["verdict"]["gaps"]
                    self.assertEqual([x.partition(",")[0] for x in gaps], ["Сравнить не с чем"] * (want == 3))

    def test_failed_self_check_is_not_a_regression(self) -> None:
        """Самопроверка сканера не прошла: проверено не всё, но в самой программе ничего не отвалилось."""
        for cid in SELF:
            old, bad, good = (
                rep("1.0.0", blind(cid, "pass")),
                rep("1.1.0", blind(cid)),
                rep("1.1.0", blind(cid, "pass")),
            )
            with self.subTest(cid):
                self.assertEqual(self.code([copy.deepcopy(bad), copy.deepcopy(bad)], old), 3)
                kept, diff = self.saved.call_args.args[:2]
                self.assertEqual((diff["regressed"], diff["appeared"]), ([], []))
                self.assertEqual(report.compare(good, bad)["fixed"], [])
                text = report.summary(kept, diff)
                self.assertIn("Проверено не всё: Не прошла самопроверка сканера: ", text)
                self.assertNotIn("  отвалилось  ", text)
                self.assertEqual(self.code([copy.deepcopy(bad), copy.deepcopy(good)], old), 0, "удачный повтор снимает")
                # прошлой версии нет: сравнение отключено или выпуск недоступен
                alone, away = ("--baseline", "no"), release.Unavailable("нет сети")
                for base, argv, want in ((None, alone, 0), (away, (), 3)):
                    self.assertEqual(self.code([copy.deepcopy(bad), copy.deepcopy(bad)], base, *argv), 3)
                    kept, diff = self.saved.call_args.args[:2]
                    self.assertIn("Не прошла самопроверка сканера: ", report.summary(kept, diff))
                    self.assertEqual(self.code([copy.deepcopy(bad), copy.deepcopy(good)], base, *argv), want)

    def test_same_failure_in_both_is_named(self) -> None:
        """Первый же вызов раздела не прошёл в обеих версиях: остальные проверки раздела ничего не значат."""
        self.assertEqual(report.blocked(rep("1.0.0", check("a", "fail"), check("http.init"))), [])
        for cid, cause in (
            ("http.init", ""),
            ("index.build.edt", ""),
            ("session.ext", ""),
            ("tool.t", "answer-error"),
            ("tool.t.exists", "tool-missing"),
        ):
            new, old = (rep(v, check(cid, "fail", cause=cause)) for v in ("1.1.0", "1.0.0"))
            with self.subTest(cid):
                self.assertEqual(self.code([new], old), 3)

    def test_summary_says_what_was_not_checked(self) -> None:
        self.assertEqual(self.code([rep("1.1.0", check("a"))], release.Unavailable("нет сети")), 3)
        text = report.summary(*self.saved.call_args.args[:2])
        self.assertRegex(text, "(?m)^Проверено не всё: Сравнить не с чем.*нет сети")

    def test_wrong_key_is_not_a_crash(self) -> None:
        argv = [sys.executable, scan.__file__, "--source", str(HERE)]
        self.assertEqual(subprocess.run(argv, capture_output=True, timeout=60).returncode, 4)


class Shape(unittest.TestCase):
    def test_paths(self) -> None:
        value = {"forms": ["a"], "rows": [{"a": 1}, {"b": {"c": 0, "d": None, "e": ""}}], "Имя склада": 1, "hint": None}
        want = {"forms", "forms[]", "rows", "rows[]", "rows[].a", "rows[].b", "rows[].b.c", "*"}
        self.assertEqual(fields(value), want)
        self.assertEqual((shape("Процедура А()"), shape(" ")), (["текст"], []))

    def test_fields_of_every_answer_are_remembered(self) -> None:
        """Поля сравниваются у каждого удачного ответа, даже если его текст не сохранён. Отказ полей не даёт."""
        lab, stand = Lab([]), mock.Mock()
        lab.stands["cf"] = stand
        for raw, want in (
            ('{"rows": [{"a": 1}], "has_more": true}', {"rows", "rows[]", "rows[].a", "has_more", "has_more=true"}),
            ("[]", set()),
            *((x, None) for x in ("!KeyError: 'x'", "", '{"error": "нет такого объекта"}', "не JSON")),
        ):
            with self.subTest(raw):
                lab.calls, lab.fields, stand.session.show.return_value = {}, {}, raw
                lab.call("t", {"limit": 1})
                self.assertEqual(lab.fields, {} if want is None else {"t": {"cf t(limit=1)": want}})
        self.assertEqual(lab.snap, {})
        stand.session.show.return_value = '{"has_more": true}'
        lab.call("t")
        self.assertEqual(lab.fields["t"]["cf t()"], {"has_more"}, "предела в вызове нет, и обрезки могло не быть")

    def test_marks_are_named_by_the_program(self) -> None:
        """Каждое слово пометки взято из исходников. Пропажа пометки - улучшение, пропажа данных - нет."""
        keys = r"""["']([a-z_]+)["'](?=\s*:|\]\s*=)"""
        real = {x for p in (HERE.parents[1] / "src").rglob("*.py") for x in re.findall(keys, p.read_text("utf-8"))}
        for word in (*lab_module.MARKS.split(), "reason", "exact", "available"):
            self.assertTrue(any(re.fullmatch(rf"(\w+_)?{word}(_\w+)?", x) for x in real), word)
        self.assertEqual(set(lab_module.NOTES.split()) - real, set())
        for path, want in (
            ("partial", True),
            ("_meta.warnings[].text", True),
            ("rows[].exact_available", True),
            ("_meta.reason", True),
            ("rows[].reason", False),
            ("target_hint", False),
            ("rows[].note", False),
            ("has_more", True),
            ("has_more=true", False),
            ("sections.modules._meta.truncated=true", False),
        ):
            self.assertEqual(lab_module.marked(path), want, path)

    def test_new_empty_field_does_not_empty_the_answer(self) -> None:
        """Рядом с данными появился новый пустой список или словарь: ответ не пуст."""
        for v, blank in (
            ({"rows": []}, True),
            ({"rows": [], "total": 0, "_meta": {"a": 1}, "hint": "нет"}, True),
            ({"rows": [], "warnings": ["нет"]}, True),
            ({"rows": [], "total": 2}, False),
            ({"found": False, "path": []}, False),
            ({"a.bsl": "текст", "notes": []}, False),
            ({"rows": [1], "notes": {}}, False),
        ):
            self.assertEqual(Answer("t", {}, "cf", json.dumps(v)).blank, blank, v)
        for had, now, want in ((["name"], '{"notes": []}', 0), (["rows", "rows[]"], '{"rows": []}', 1), ([], "[]", 1)):
            old, new = rep("1.0.0"), {**rep("1.1.0"), "blank": {"cf t()": now}}
            old["fields"]["t"]["cf t()"] = had
            self.assertEqual(len(report.compare(new, old)["refused"]), want, now)

    def test_emptied_list_is_lost(self) -> None:
        def lost(was: Any, now: Any) -> list[str]:
            old, new = rep("1.0.0"), rep("1.1.0")
            old["fields"]["t"]["cf t()"], new["fields"]["t"]["cf t()"] = shape(was), shape(now)
            return [f["field"] for f in report.compare(new, old)["fields"]]

        self.assertEqual(lost({"kinds": ["a"]}, {"kinds": []}), ["kinds[]"])
        self.assertEqual(lost([{"a": 1}], []), ["[]"], "вложенное отдельно не называем")
        self.assertEqual(lost({"name": "а", "file": "б", "n": 1}, {"name": None, "file": "", "n": 0}), ["file", "name"])
        self.assertEqual(lost({"name": None, "hint": "а"}, {"hint": None}), [], "и раньше не было")
        self.assertEqual(lost({"hints": ["a"], "skipped_files": ["b"]}, {"hints": [], "skipped_files": []}), [])

    def test_machine_paths_are_hidden(self) -> None:
        lab = Lab([])
        lab.add(
            "a", "", False, actual=r'"C:\Users\Имя Фамилия\venv\Lib\site-packages\rlm.py" и /home/u/rlm-map-ab_1/x/s'
        )
        self.assertEqual(lab.checks[0]["actual"], r'"…/site-packages\rlm.py" и ~/s')
        home = str(HOME / "x" / "y")
        for text in (home, json.dumps(home), json.dumps(json.dumps(home))):  # путь бывает и внутри вложенного JSON
            self.assertNotIn(HOME.name, norm(text))

    def test_same_answers_of_two_runs_are_equal(self) -> None:
        def run(name: str, digest: str) -> str:
            root = rf"C:\Temp\rlm-map-{name}\x\m"
            return norm(
                json.dumps(
                    {
                        "path": root + r"\project\main",
                        "db": rf"{root}\home\index\{digest}\a.db",
                        "git_head_commit": digest,
                    }
                )
            )

        self.assertEqual(run("ab12cd", "0123456789ab"), run("zz_9", "ba9876543210"))


class Processes(unittest.TestCase):
    INIT = (
        "for line in sys.stdin:\n    m = json.loads(line)\n"
        "    if m.get('method') == 'initialize': print(json.dumps({'id': m['id'], 'result': {}}), flush=True)\n"
    )

    def setUp(self) -> None:
        self.box, self.lab = Path(tempfile.mkdtemp()), Lab([])
        self.addCleanup(server.remove, self.box)  # Windows отпускает файлы завершённого процесса не сразу

    def program(self, body: str) -> list[str]:
        path = self.box / "program.py"
        path.write_text(f"import json, os, sys, time\n{body}", encoding="utf-8")
        return [PYTHON, str(path)]

    def server(self, body: str) -> contextlib.AbstractContextManager[Server]:
        return self.lab.server(self.program(body), self.box / "home")

    def statuses(self) -> dict[str, str]:
        checks.protocol(self.lab)
        return {c["id"]: c["status"] for c in self.lab.checks}

    def test_hung_server_is_stopped(self) -> None:
        with self.server(self.INIT) as s:
            self.assertIn("silent", s.rpc("x", timeout=0.2))
            self.assertTrue(s.alive(), "один долгий ответ ещё не зависание")
            s.rpc("x", timeout=0.2)
            s.p.wait(5)
            self.assertIn("dead", s.rpc("x", timeout=30))
        self.assertEqual(self.statuses()["server.alive"], "fail")

    def test_no_answer_to_last_call(self) -> None:
        with self.server(self.INIT) as s:
            s.rpc("x", timeout=0.2)
        self.assertIn("нет ответа на последний вызов", self.lab.fallen[0])

    def test_notifications_are_not_an_answer(self) -> None:
        body = (
            self.INIT
            + "    elif 'id' in m:\n        while True: print(json.dumps({'id': m['id']}), '{}', sep='\\n', flush=True)\n"
        )
        with self.server(body) as s:
            self.assertIn("silent", s.rpc("x", timeout=0.5))
            s.p.kill()

    def test_closed_output_is_a_crash(self) -> None:
        with self.server(self.INIT + "    elif 'id' in m: os.close(1); time.sleep(60)\n") as s:
            self.assertIn("dead", s.rpc("x", timeout=30))
        self.assertEqual(len(self.lab.fallen), 1)

    def test_crash_is_remembered(self) -> None:
        with self.server(self.INIT):
            pass
        self.assertEqual(self.lab.fallen, [])
        with self.server(self.INIT + "    elif 'id' in m: sys.exit('сбой внутри')\n") as s:
            self.assertIn("dead", s.rpc("x"))
        self.assertIn("сбой внутри", self.lab.fallen[0])

    def test_crash_at_exit(self) -> None:
        """Упал, когда клиент закрыл ввод: прогон выполнен, но повтором такое не снимается."""
        for ending, crash in (("os.abort()", True), ("sys.exit(1)", None)):
            self.lab = Lab([])
            with self.server(self.INIT + ending + "\n"):
                pass
            self.assertEqual((self.lab.fallen, self.statuses()["server.exit"]), ([], "fail"))
            self.assertEqual([c.get("crash") for c in self.lab.checks if c["id"] == "server.exit"], [crash])

    def test_time_is_over(self) -> None:
        with self.server(self.INIT) as s, mock.patch.object(Server, "until", 0):
            self.assertIn("время прогона вышло", s.rpc("x")["silent"])

    def test_every_answer_in_time_but_the_run_is_too_long(self) -> None:
        for until, want in ((0, "fail"), (float("inf"), "pass")):
            self.lab = Lab([])
            with self.subTest(until), mock.patch.object(Server, "until", until):
                self.assertEqual(self.statuses()["server.alive"], want)

    def test_junk_and_traces_are_noticed(self) -> None:
        trace = "Traceback (most recent call last):\\n  File x\\nKeyError: 'a'\\n"
        body = f"print('[1]', flush=True)\nprint('text', flush=True)\nsys.stderr.write({trace!r})\n".replace(
            "\\\\", "\\"
        )
        with self.server(body + self.INIT) as s:
            self.assertIn("silent", s.rpc("x", timeout=0.2))
            s.late = 0
        got = self.statuses()
        self.assertEqual(
            [got[f"server.{x}"] for x in ("alive", "exit", "stdout", "log")], ["pass", "pass", "fail", "fail"]
        )

    def test_cancelled(self) -> None:
        with mock.patch.object(Server, "until", 0), mock.patch.object(Server, "cancelled", False):
            with self.server(self.INIT) as s:
                Server.cancel()
                s.p.wait(5)
                self.assertRaises(Down, Server, self.program(self.INIT), self.box / "next")

    def test_command_line(self) -> None:
        def run(body: str) -> subprocess.CompletedProcess:
            return command(self.program(body), clean_env(self.box / "home"), self.box)

        self.assertEqual(run("print(1)").stdout, "1\n")
        self.assertEqual(run("sys.exit(1)").returncode, 1, "отказ - ещё не падение")
        for until, body, word in (
            (0, "", "не запускалась"),
            (time.monotonic() + 1, "time.sleep(60)", "не завершилась"),
            (float("inf"), "os.abort()", "упала"),
        ):
            self.lab = Lab([])
            with self.subTest(word), mock.patch.object(Server, "until", until):
                checks.guard(self.lab, lambda _, body=body: run(body))
            self.assertIn(word, self.lab.fallen[0])
            self.assertEqual(self.lab.checks, [])

    def test_index_command_crashed(self) -> None:
        """Падение в одной из многих правок останавливает выпуск, а отказ с кодом 1 - обычный сбой проверки."""
        case = index_checks.CASES[:1]
        for body, fallen in (("os.abort()", True), ("sys.exit(1)", False)):
            self.lab, argv = Lab([]), self.program(body)
            with (
                self.subTest(body),
                mock.patch.object(index_checks, "CASES", case),
                mock.patch.object(index_checks, "command", lambda a, env, cwd: command(argv, env, cwd)),
                mock.patch.object(index_checks.shutil, "which", return_value=None),
            ):
                index_checks.run(self.lab, self.box, self.box / "i")
            self.assertEqual((bool(self.lab.fallen), bool(self.lab.checks)), (fallen, not fallen))

    def web(self, body: str) -> dict[str, str]:
        self.lab, argv = Lab([]), self.program(body)
        with mock.patch.object(server_checks, "serve", lambda venv, *a: [*argv, a[-1]]):
            server_checks.web(self.lab, self.box, self.box / "w")
        return {c["id"]: c["status"] for c in self.lab.checks}

    def http(self) -> dict:
        return next(c for c in self.lab.checks if c["id"] == "http.alive")

    def test_http_waits_no_longer_than_the_run(self) -> None:
        begin = time.monotonic()
        bind = "import socket\ns = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(50); time.sleep(60)\n"
        with mock.patch.object(Server, "until", begin + 3):
            self.assertEqual(self.web(bind)["http.alive"], "fail")
        self.assertIn("не начал отвечать", self.http()["actual"])
        self.assertNotIn("crash", self.http(), "запуск бывает долгим и у исправного сервера: решает повтор")
        self.assertLess(time.monotonic() - begin, 25)

    def test_http_server_died(self) -> None:
        got = self.web("sys.exit('порт не открыть')\n")
        self.assertEqual((got["http.health"], got["http.alive"], self.http().get("crash")), ("fail", "fail", True))
        self.assertIn("порт не открыть", self.http()["actual"])

    def test_http_foreign_host_accepted(self) -> None:
        body = (
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(REPLY)\n"
            "    def do_POST(self): self.rfile.read(int(self.headers['Content-Length'])); self.do_GET()\n"
            "HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n"
        )
        for reply, init in ({"id": 1, "result": {}}, "pass"), ({}, "fail"), ({"method": "notifications/x"}, "fail"):
            got = self.web(f"REPLY = {json.dumps(reply).encode()!r}\n{body}")
            with self.subTest(reply):
                self.assertEqual(
                    [got[f"http.{x}"] for x in ("health", "init", "origin", "host", "alive")],
                    ["pass", init, "fail", "fail", "pass"],
                )
            self.assertEqual(self.lab.fallen, [])

    def test_http_answer_by_one_byte(self) -> None:
        """Сервер присылает ответ по байту: каждый байт приходит в срок, а весь ответ - нет."""
        body = (
            "import socket, threading\n"
            "def drip(c):\n    c.recv(9999)\n    for b in b'HTTP/1.1 200 OK\\r\\nX: ' + b'x' * 60: c.send(bytes([b])); time.sleep(0.3)\n"
            "s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(50)\n"
            "while True: threading.Thread(target=drip, args=(s.accept()[0],), daemon=True).start()\n"
        )
        begin = time.monotonic()
        with mock.patch.object(Server, "until", begin + 3):
            self.assertEqual(self.web(body)["http.health"], "fail")
        self.assertLess(time.monotonic() - begin, 25)

    def test_own_settings_are_dropped(self) -> None:
        foreign = {"RLM_LLM_API_KEY": "x", "OPENAI_API_KEY": "x", "https_proxy": "http://localhost", "GIT_DIR": "x"}
        with mock.patch.dict("os.environ", foreign):
            env = clean_env(self.box / "home")
        self.assertFalse(set(foreign) & set(env))
        self.assertTrue(env["RLM_INDEX_DIR"].startswith(str(self.box)))

    def test_own_git_hooks_do_not_run(self) -> None:
        hook, stand = self.box / "hooks/pre-commit", self.box / "stand"
        stands.write(self.box, {"hooks/pre-commit": "#!/bin/sh\nexit 1\n", "stand/a.bsl": "А = 1;"})
        hook.chmod(0o755)
        own = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": str(hook.parent)}
        with mock.patch.dict("os.environ", own):
            stands.commit(stand)

    def test_stand_does_not_depend_on_home_git_files(self) -> None:
        """attributes и ignore из домашней папки git читает и без настроек: модули станут двоичными или не попадут в коммит."""
        stand, module = self.box / "stand", "CommonModules/Цены/Ext/Module.bsl"
        text = {"home/git/attributes": "*.bsl binary\n", "home/git/ignore": "*.bsl\n", f"stand/{module}": "А = 1;\n"}
        stands.write(self.box, text)
        with mock.patch.dict(
            "os.environ", {"XDG_CONFIG_HOME": str(self.box / "home"), "GIT_DIR": str(self.box / "чужой")}
        ):
            stands.commit(stand)
            env = clean_env(self.box)  # с ним работает и сам сервер
            found = subprocess.run(["git", "grep", "-n", "А = 1", "HEAD"], cwd=stand, env=env, capture_output=True)
        self.assertIn(":1:А = 1;", found.stdout.decode())
        self.assertFalse((self.box / "чужой").exists())

    def test_only_main_stand_is_required(self) -> None:
        for bad in ("cf", "ext"):

            class Stand(mock.Mock):
                def open(self, _: Path) -> None:
                    if self.name == bad:
                        raise Down("упал")
                    self.built, self.session = None, mock.Mock(id="1", start={})

            def make(name: str, *_: Any) -> Stand:
                s = Stand()
                s.name = name
                return s

            self.lab = Lab([])
            with self.subTest(bad), mock.patch.object(stands, "Stand", make):
                if bad == "cf":
                    self.assertRaises(Down, stands.build, self.lab, self.box, self.box)
                else:
                    stands.build(self.lab, self.box, self.box)
                    self.assertEqual((len(self.lab.fallen), len(self.lab.stands)), (1, 4))


class Releases(unittest.TestCase):
    def test_failure_is_unavailable(self) -> None:
        for exc in (OSError("нет сети"), http.client.IncompleteRead(b"")):
            with self.subTest(exc), mock.patch("urllib.request.urlopen", side_effect=exc), mock.patch("time.sleep"):
                self.assertRaises(release.Unavailable, release.fetch, "https://example.invalid/")
        for body in (
            b"<html>",
            b"[]",
            b"{}",
            b'{"releases": null}',
            b'{"releases": {"1.0.0": null}}',
            b'{"releases": []}',
        ):
            with self.subTest(body), mock.patch.object(release, "fetch", return_value=body):
                self.assertRaises(release.Unavailable, release.published)

    def test_archive_without_sources_is_not_a_crash(self) -> None:
        empty = io.BytesIO()
        tarfile.open(fileobj=empty, mode="w:gz").close()
        with tempfile.TemporaryDirectory() as tmp, mock.patch("builtins.print"):
            with mock.patch.object(release, "fetch", return_value=empty.getvalue()):
                self.assertIsNone(release.source("1.0.0", Path(tmp)))

    def test_baseline(self) -> None:
        file, gone = {"yanked": False}, {"yanked": True}
        found = {"1.9.0": [file], "1.10.0": [file], "1.11.0": [gone], "1.12.0": [], "1.13.0rc1": [file]}
        with mock.patch.object(release, "fetch", return_value=json.dumps({"releases": found}).encode()):
            self.assertEqual(release.published(), "1.10.0", "отозванный, пустой и предварительный не годятся")
            self.assertEqual(release.published("1.10.0"), "1.9.0")
            self.assertEqual(release.published("1.10.0", same=True), "1.10.0", "своя сборка между выпусками")
            self.assertRaises(release.Unavailable, release.published, "1.9.0")

    def test_release_is_not_compared_with_itself(self) -> None:
        """Задачу выпуска повторили, когда пакет уже опубликован: сравнивать надо всё равно с прошлым выпуском."""
        found = json.dumps({"releases": {v: [{"yanked": False}] for v in ("1.9.0", "1.10.0")}}).encode()
        for publish, want in ((True, "1.9.0"), (False, "1.10.0")):
            args = mock.Mock(baseline=None, source=Path("."), publish=publish)
            with mock.patch.object(release, "fetch", return_value=found), mock.patch.object(scan, "by_version") as run:
                scan.previous(args, "1.10.0")
            self.assertEqual(run.call_args.args[0], want)
        job = HERE.parents[1] / ".github/workflows/release-scan.yml"
        self.assertIn("args+=(--source . --publish)", job.read_text(encoding="utf-8"))

    def by_version(self, runs: list[dict], ready: str = "", seconds: float = 1) -> dict:
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as s:
            if ready:
                (Path(tmp) / "1.0.0").mkdir()
                (Path(tmp) / "1.0.0/report.json").write_text(ready, encoding="utf-8")
            s.enter_context(mock.patch.object(scan, "scan", side_effect=runs))
            s.enter_context(mock.patch.object(scan, "save"))
            s.enter_context(mock.patch.object(release, "get"))
            s.enter_context(mock.patch.object(release, "source"))
            s.enter_context(mock.patch("time.monotonic", side_effect=[0, seconds]))
            s.enter_context(mock.patch("builtins.print"))
            return scan.by_version("1.0.0", mock.Mock(out=Path(tmp), fresh=False))

    def test_previous_release_is_repeated_once(self) -> None:
        cut, full = rep("1.0.0", check("server.start", "fail")), rep("1.0.0", check("a"))
        self.assertIs(self.by_version([cut, full]), full)
        self.assertIs(self.by_version([cut], seconds=scan.LIMIT), cut, "зависшую версию второй раз не ждём")
        for ready in (*UNFIT.values(), json.dumps(cut), *(json.dumps(rep("1.0.0", blind(i))) for i in SELF)):
            with self.subTest(ready):
                self.assertIs(self.by_version([full], ready), full)
        self.assertEqual(self.by_version([], json.dumps(full)), full)


class Files(unittest.TestCase):
    def test_lists_are_readable(self) -> None:
        scan.accepted()
        for e in scan.known():
            self.assertTrue(
                e["url"].startswith(release.REPO + "/issues") and e["title"] and (e.keys() & {"checks", "causes"})
            )

    def test_range_refused_on_linux_is_described(self) -> None:
        """Описан один отказ git: диапазон [а-я] на Linux. Другой ответ на тот же вызов остаётся новой ошибкой."""
        refused = {"results": [], "error": "pattern отвергнут git grep -E: Invalid collation character"}
        for v, known in ((refused, True), ({**refused, "error": "нет git"}, False), ({"results": []}, False)):
            with self.subTest(v):
                lab = Lab(scan.known())
                lab.schema = {"git_search": {"params": {}}}
                lab.call = lambda tool, args=None, stand="cf", v=v, **_: Answer(tool, args or {}, stand, json.dumps(v))
                checks.text(lab)
                c = next(c for c in lab.checks if c["id"] == "text.git.range")
                self.assertEqual((c["status"], "known" in c), ("fail", known))

    def test_page_is_built(self) -> None:
        old, new = rep("1.0.0", check("a")), rep("1.1.0", check("a", "fail"))
        for r in (old, new):
            r.update(version_line="", platform="", date="", python="3.12", static={})
        diff = report.compare(new, old)
        scan.stops(new, old, diff, [])
        with tempfile.TemporaryDirectory() as tmp:
            report.html(new, diff, Path(tmp) / "map.html")
            page = (Path(tmp) / "map.html").read_text(encoding="utf-8")
        self.assertNotIn("/*DATA*/null", page)
        self.assertIn('"stops":{"a"', page)
        for line in page.splitlines():
            if "ничего не отвалилось" in line.lower():
                self.assertIn("GAPS.length?", line, "проверено не всё: эта фраза неуместна на любой вкладке")

    def test_names_of_the_answer_are_checked(self) -> None:
        """Имя, файл или строка, которых в эталоне нет, не должны потеряться среди верных."""
        right = {"category": "Documents", "object_name": "ЗаказПокупателя", "file": "Documents/ЗаказПокупателя.xml"}
        call = {"path": effects.CALLS, "line": 2}
        self.assertEqual(rows.strangers([right, call, {"used_in": "Document.ЗаказПокупателя.Attribute.Склад"}]), [])
        for wrong in (
            {**right, "category": "Catalogs"},
            {**right, "object_name": "НетТакого"},
            {**right, "file": "Catalogs/Контрагенты.xml"},
            {"module_path": "CommonModules/НетТакого/Ext/Module.bsl"},
            {**call, "line": 9999},
            {"used_in": "Document.НетТакого.Attribute.Склад"},
            {"source_kind": "ScheduledJob", "source_name": "НетТакого"},
            {**right, "file": ""},
            {**right, "file": "Documents.ЗаказПокупателя"},
            {**right, "category": None},
            {"used_in": ""},
            {**call, "line": "2"},
            {"file": right["file"], "attr_name": "НетТакого"},
        ):
            with self.subTest(wrong):
                self.assertTrue(rows.strangers({"rows": [right, wrong]}))

    def test_every_field_and_number_is_checked(self) -> None:
        """Верная строка находится и тогда, когда у всех строк чужой владелец, есть повтор или неверно число над списком."""
        method = {
            "name": "Курс",
            "type": "Функция",
            "is_export": True,
            "line": 16,
            "end_line": 18,
            "params": ["Валюта"],
        }
        found = {**method, "module_path": effects.PRICES, "object_name": "Цены", "owner": "main"}
        caller = {
            "file": effects.CALLS,
            "caller_name": "ДваРаза",
            "caller_is_export": True,
            "line": 6,
            "module_type": "Module",
            "call_kind": "call",
            "object_name": "Запуск",
            "target_key": f"{names.path(effects.PRICES)}::пересчитать",
        }
        issue = {
            "file": effects.CALLS,
            "line": 25,
            "caller": "МенеджерСправочника",
            "expression": "Справочники.Договоры.Подобрать();",
            "kind": "manager",
        }
        total = {
            "issues": [issue],
            "total": 1,
            "returned": 1,
            "has_more": False,
            "truncated": False,
            "by_kind": {"manager": 1},
        }
        sums = {
            "files_matched": 1,
            "occurrences": 9,
            "top": [{"file": effects.CALLS, "count": 9}],
            "groups": [{"key": "CommonModules", "count": 9}],
        }
        field = {"name": "Контрагент", "synonym": "Покупатель", "type": ["CatalogRef.Контрагенты"]}
        event = {"name": "ПередЗаписьюЦен", "event": "BeforeWrite", "file": "EventSubscriptions/ПередЗаписьюЦен.xml"}
        event |= {
            "handler": "CommonModule.ОбщегоНазначения.ПриЗаписиСправочника",
            "handler_module": "ОбщегоНазначения",
            "handler_procedure": "ПриЗаписиСправочника",
        }
        order = {
            "category": "Documents",
            "object_name": "ЗаказПокупателя",
            "forms": ["ФормаДокумента", "ФормаСписка"],
            "posting": "Allow",
        }
        writer = {
            "name": "ТоварыНаСкладах",
            "lines": [11, 13],
            "file": "Documents/ЗаказПокупателя/Ext/ObjectModule.bsl",
        }
        place = {k: x for k, x in method.items() if k != "name"} | {"file": effects.PRICES}
        step = {
            "name": "РассчитатьСумму",
            "module_path": "CommonModules/РаботаСЗаказами/Ext/Module.bsl",
            "call_line": 4,
            "call_kind": "call",
        }
        last = {"name": "ОкруглитьСумму", "module_path": effects.COMMON, "call_line": None, "call_kind": None}
        way = {"found": True, "from": step["name"], "to": last["name"], "path": [step, last], "depth": 1}
        part = {"raw_content": ["Catalog.Склады"], "total_objects": 1}
        part["standard_objects"] = [{"type": "Catalog", "name": "Склады", "is_custom": False}]
        shared = f"{names.path(effects.COMMON)}::округлитьсумму"
        start = {"edge_type": "form_event", "source_name": "ФормаДокумента", "detail": "Контрагент.StartChoice"}
        start |= {"file": "Documents/ЗаказПокупателя/Forms/ФормаДокумента/Ext/Form.xml", "target_key": None}
        start["caller_name"] = "КонтрагентНачалоВыбора"
        around = {"edge_type": "cfe_override", "file": effects.COMMON, "line": 1, "target_key": shared}
        hit = {"source_type": "method", "text": "Курс", "path": effects.PRICES, "detail": found}
        layout = {
            "name": "ОсновнаяСхема",
            "owner_ref": "Report.АнализПродаж",
            "file": "Reports/АнализПродаж/Templates/ОсновнаяСхема.xml",
        }
        form = {"form_name": "ФормаВыбора", "file": "Catalogs/Контрагенты/Forms/ФормаВыбора/Ext/Form.xml"}
        flags = {"module_name": "Цены", "global": False, "server": True, "file": "CommonModules/Цены.xml"}
        for right, changes in (
            (
                found,
                (
                    {"owner": "extension:Доработки"},
                    {"object_name": "Запуск"},
                    {"line": 17},
                    {"end_line": 17},
                    {"is_export": False},
                    {"params": []},
                    {"type": "Процедура"},
                ),
            ),
            (
                caller,
                (
                    {"caller_name": "Прямо"},
                    {"caller_is_export": False},
                    {"module_type": "ObjectModule"},
                    {"object_name": None},
                    {"call_kind": "background"},
                    {"target_key": "Чужой/Module.bsl::пересчитать"},
                ),
            ),
            (issue, ({"caller": "Прямо"}, {"expression": "Цены.Курс();"})),
            (
                total,
                (
                    {"total": 2},
                    {"returned": 2},
                    {"has_more": True},
                    {"by_kind": {"metadata": 1}},
                    {"issues": [issue, issue]},
                ),
            ),
            (sums, ({"occurrences": 10}, {"files_matched": 2})),
            (field, ({"synonym": "Склад"}, {"type": ["CatalogRef.Склады"]}, {"synonym": None}, {"type": None})),
            ({"name": "Карточка", "synonym": None, "template_type": None}, ({"template_type": "SpreadsheetDocument"},)),
            (event, ({"event": "OnWrite"}, {"handler_module": "Цены"}, {"handler": "CommonModule.Цены.Курс"})),
            (order, ({"forms": ["ФормаДокумента"]}, {"forms": [*order["forms"], "ФормаОтчета"]}, {"posting": "Deny"})),
            (flags, ({"global": True}, {"server": False})),
            (start, ({"source_name": "ФормаСписка"}, {"detail": "Контрагент.OnOpen"})),
            (around, ({"file": effects.PRICES}, {"line": 2}, {"target_key": "Чужой/Module.bsl::округлитьсумму"})),
            (hit, ({"text": "Ку"}, {"text": "Курсы"}, {"text": "Цены"})),
            (layout, ({"owner_ref": "Report.Другой"}, {"owner_ref": "Document.АнализПродаж"})),
            ({**form, "module_path": ""}, ({"form_name": "ФормаЭлемента"}, {"module_path": effects.PRICES})),
            ({"path": "Ext/SessionModule.bsl", "category": None, "object_name": None}, ()),
            ({"path": effects.PRICES, "category": "CommonModules"}, ({"category": None}, {"category": "Catalogs"})),
            (writer, ({"lines": [11]}, {"lines": [11, 12]}, {"name": "Хозрасчетный"})),
            (place, ({"line": place["line"] + 1},)),
            (part, ({"standard_objects": [{**part["standard_objects"][0], "is_custom": True}]},)),
            (
                way,
                (
                    {"path": [{**step, "call_line": 13}, last]},
                    {"path": [{**step, "call_line": 5}, last]},
                    {"path": [last]},
                    {"depth": 2},
                    {"found": False},
                    {"path": [{**step, "module_path": effects.PRICES}, last]},
                    {"path": [{**step, "call_kind": None}, last]},
                    {"path": [step, {**last, "call_kind": "call"}]},
                    {"path": [step, {**last, "module_path": effects.PRICES}]},
                ),
            ),
            ({**way, "found": False, "path": None, "depth": 0}, ({"depth": 1}, {"found": True})),
            # число в _meta - о вызывающих, а не о списке, который лежит в ней
            ({"_meta": {"returned": 2, "overrides": []}}, ({"returned": 2, "overrides": []},)),
        ):
            self.assertEqual(rows.odd([right]), [])
            for wrong in changes:
                with self.subTest(wrong):
                    self.assertTrue(rows.odd([{**right, **wrong}]))

    def test_list_is_compared_whole(self) -> None:
        """Лишняя строка с существующим именем и потерянная строка видны, когда весь список известен."""
        paths = ["Catalogs/Контрагенты/Ext/ManagerModule.bsl", "Catalogs/Контрагенты/Ext/ObjectModule.bsl"]
        plan = [
            {"ref": "Catalog.Контрагенты", "auto_record": True},
            {"ref": "Document.ЗаказПокупателя", "auto_record": False},
        ]
        plan.append({"ref": "Constant.ОсновнойСклад", "auto_record": False})
        mask = {"pattern": "Catalogs/Контрагенты/Ext/*.bsl"}
        for got, ok in ((paths, True), (paths[:1], False), ([*paths, effects.PRICES], False)):
            self.assertEqual(not rows.partial(Answer("glob_files", mask, "cf", json.dumps(got))), ok)
        for got, ok in (
            (plan, True),
            (plan[:2], False),
            ([*plan, {"ref": "Catalog.Склады", "auto_record": True}], False),
        ):
            lab = Lab([])
            lab.schema = {"find_exchange_plan_content": {}}
            lab.call = lambda tool, args, got=got: Answer(tool, args, "cf", json.dumps(got))
            whole(lab)
            self.assertEqual([(c["id"], c["status"] == "pass") for c in lab.checks], [("whole.plan", ok)])
        # новое поле - не ошибка, а другое значение, потерянное поле и лишняя строка - ошибка
        for got, ok in (({"a": 1, "b": 2}, True), ({"a": 2}, False), ({"b": 1}, False), (1, False)):
            self.assertEqual(same([got], [{"a": 1}]), ok, got)
        self.assertFalse(same([{"a": 1}, {"a": 1}], [{"a": 1}]))

    def replay(self, step: Any, answers: dict[tuple[str, str], Any], **schema: Any) -> dict[str, str]:
        """Шаг проверок на готовых ответах: {(стенд, помощник): ответ или функция от параметров}. Остальные пусты."""

        def call(tool: str, args: dict | None = None, stand: str = "cf", **_: Any) -> Answer:
            v = answers.get((stand, tool), [])
            v = v(args or {}) if callable(v) else v
            return Answer(tool, args or {}, stand, v if isinstance(v, str) and v[:1] == "!" else json.dumps(v))

        lab = Lab([])
        lab.schema = {t: {"params": p} for t, p in schema.items()}
        lab.stands = dict.fromkeys(("cf", "edt", "cf-live"))
        with mock.patch.object(lab, "call", call):
            step(lab)
        return {c["id"]: c["status"] for c in lab.checks}

    def test_correct_answer_instead_of_known_error_passes(self) -> None:
        """Лишний вызывающий уже описан и сверяется отдельно: без него ответ верен, а с чужим рядом - нет."""
        kinds = {"ВФоне": [22], "ДваРаза": [6, 7], "ДругимРегистром": [21], "Прямо": [2], "ЧерезПеременную": [12]}
        right = [
            {"caller_name": n, "line": i, "call_kind": "background" if n == "ВФоне" else "call"}
            for n, lines in kinds.items()
            for i in lines
        ]
        known = {"caller_name": "ОдноимённыйПараметр", "line": 29, "call_kind": "call"}
        for got, want in (
            (right, "pass"),
            ([*right, known], "pass"),
            ([*right, {**known, "caller_name": "Курс"}], "fail"),
            ([*right, {**right[0], "call_kind": "form_event"}], "pass"),  # привязка, а не вызов
        ):
            found = self.replay(whole, {("cf", "find_callers_context"): {"callers": got}}, find_callers_context={})
            self.assertEqual(found, {"whole.callers": want})

    def test_expected_fixes_of_known_errors_pass(self) -> None:
        """Каждое исправление описанной ошибки можно сделать двумя способами: сканер принимает оба."""
        shadow = {"file": effects.USES, "caller_name": "ОдноимённыйПараметр", "line": 29, "call_kind": "call"}
        opens = {
            "file": "CommonForms/ФормаВопроса/Ext/Form.xml",
            "caller_name": "",
            "line": None,
            "call_kind": "form_event",
        }
        for name, got, want in (
            ("строка есть", [shadow], "fail"),
            ("строки нет", [], "pass"),
            ("строка помечена неточной", [{**shadow, "edge_exact": False}], "pass"),
            ("привязка формы отдельным видом", [opens], "pass"),
            ("чужая строка", [{**shadow, "caller_name": "Другой", "edge_exact": False}], "fail"),
        ):
            with self.subTest(name):
                found = self.replay(checks.calls, {("cf", "find_callers_context"): {"callers": got}})
                self.assertEqual(found["calls.cf.Курс.лишние"], want)
        hint = next(
            x for x in effects.EFFECTS if x[:2] == ("find_callers_context", "module_hint") and "ПриОткрытии" in str(x)
        )
        meta = {"target_key": "CommonForms/ФормаВопроса/Ext/Form/Module.bsl::приоткрытии"}
        for got, ok in (([], True), ([opens], True), ([shadow], False)):
            with self.subTest(got):
                self.assertEqual(hint.test({"callers": got, "_meta": meta}, {}), ok)
        catalog = {"type": "СправочникСсылка.Договоры", "file": effects.DOC_MODULE, "line": 4, "declared": True}
        for via, want in (("metadata", "pass"), ("direct", "fail")):
            with self.subTest(via):
                here = {
                    "document": "Оплата",
                    "category": "Documents",
                    "file": "Documents/ЗаказПокупателя/Ext/ManagerModule.bsl",
                    "line": 8,
                    "declared": False,
                }
                back = [{**catalog, "via": "direct"}, {**catalog, "ref": "Catalog.Договоры", "line": None, "via": via}]
                v = {
                    "document": "ЗаказПокупателя",
                    "can_create_from_here": [{**here, "via": "direct"}],
                    "can_be_created_from": back,
                }
                found = self.replay(whole, {("cf", "find_based_on_documents"): v}, find_based_on_documents={})
                self.assertEqual(found["whole.based"], want)

    def test_unread_template_type_is_not_an_error(self) -> None:
        """Без индекса вид и синоним макета лежат в другом файле: null здесь верен, а пропавший макет - нет."""
        card = {"category": "Reports", "object_name": "АнализПродаж"}
        right = [{"name": "ОсновнаяСхема", "synonym": "ОсновнаяСхема", "template_type": "DataCompositionSchema"}]
        for got, known in ((right, False), ([{**right[0], "synonym": None, "template_type": None}], False), ([], True)):
            with self.subTest(got):
                v, found = flaws.mend("cf-live", "get_object_full_structure", {**card, "templates": got})
                self.assertEqual((v["templates"], bool(found)), (right, known))

    def test_kind_of_a_form_element_in_edt(self) -> None:
        """Декорация в выгрузке - LabelDecoration, в EDT - Label. Другой вид элемента - расхождение."""
        cf, edt, other = (names.value({"element_type": x}) for x in ("LabelDecoration", "Label", "InputField"))
        self.assertEqual((names.delta(cf, edt), len(names.delta(cf, other))), ([], 1))

    def test_override_is_named_by_its_annotation(self) -> None:
        path = "../ext/CommonModules/ОбщегоНазначения/Ext/Module.bsl"
        at = next(n for n, x in enumerate(rows.TEXTS[path].split("\n"), 1) if x.startswith("&"))
        for line, ok in ((at, True), (at + 1, True), (at + 9, False)):
            with self.subTest(line):
                v = {"file": path, "caller_name": "др_ОкруглитьСумму", "line": line, "call_kind": "cfe_override"}
                near = [dict(zip(("file", "caller_name", "line"), x)) for x in effects.CALLERS["ОкруглитьСумму"][1]]
                raw = json.dumps({"callers": [*near, v]})
                a = Answer("find_callers_context", {"proc_name": "ОкруглитьСумму"}, "cf", raw)
                self.assertEqual(sweep.look(a, {})[1] == [], ok)

    def test_known_error_does_not_hide_a_new_one(self) -> None:
        """В EDT у предопределённых нет кода. Эту ошибку ловит своя проверка, а остальной ответ сверяется целиком."""
        item = {"object_name": "Контрагенты", "item_name": "Розница", "item_code": "000000001", "is_folder": True}
        known, cid = {**item, "item_code": ""}, "same.edt.find_predefined(object_name='Контрагенты')"
        for got, general, flaw in (
            ([item], "pass", "pass"),
            ([known], "pass", "fail"),
            ([], "fail", "pass"),
            ([{**known, "is_folder": False}], "fail", "fail"),
            ([{**item, "item_code": "2"}], "fail", "pass"),
            ("!ValueError: не найдено", "fail", "skip"),
        ):
            with self.subTest(got):
                answers = {("cf", "find_predefined"): [item], ("edt", "find_predefined"): got}
                found = self.replay(checks.parity, answers, find_predefined={})
                self.assertEqual((found[cid], found[cid + ".code"]), (general, flaw))

    def test_module_with_a_known_error_is_checked_whole(self) -> None:
        """Метод в одну строку тянется до конца следующего. Такая карта модуля терпима, но больше ничего не прощает."""
        path = next(p for p, x in rows.SEEN.items() if len(x) > 1)
        right, known = (
            [
                {"name": x["name"], "line": x["line"] + 1, "end_line": x["last"] + 1, "is_export": x["export"]}
                | {"type": rows.WORDS[x["kind"]][0], "params": x["params"]}
                for x in seen.values()
            ]
            for seen in rows.SEEN[path]
        )
        for x in (*right, *known):
            x["type"] = "Procedure" if x["name"] == "EnglishName" else x["type"]
        self.assertEqual(len(known), len(right) - 1)
        off = [*known[:-1], {**known[-1], "end_line": known[-1]["end_line"] + 1}]
        for got, ok in (
            (right, True),
            (known, True),
            (known[1:], False),
            (known[:-1], False),
            (off, False),
            ([], False),
        ):
            with self.subTest([x["name"] for x in got]):
                a = Answer("extract_procedures", {"path": path}, "cf", json.dumps(got))
                self.assertEqual(sweep.look(a, {}) == ([], []), ok)

    def test_lost_and_foreign_rows_without_comparison(self) -> None:
        """Потеря сразу на всех стендах: между собой ответы сошлись бы, поэтому каждый сверяется с эталоном."""
        path = "Catalogs/Контрагенты/Forms/{}/Ext/Form.xml"
        event = {"element": "", "event": "OnOpen", "handler": "ПриОткрытии"}
        event |= {"element_type": "", "data_path": "", "scope": "form"}
        field = {"name": "Значение", "types": ["xs:string"], "main": False}
        full = {"handlers": [event], "commands": [], "attributes": [field]}
        forms = [{"form_name": n, "file": path.format(n), **full} for n in ("ФормаВыбора", "ФормаЭлемента")]
        query = "ВЫБРАТЬ Документ.Номер ИЗ Документ.ЗаказПокупателя КАК Документ"
        table = {"name": "Список", "types": ["cfg:DynamicList"], "main": True, "query_text": query}
        table["main_table"] = "Document.ЗаказПокупателя"
        lists = {"file": "Documents/ЗаказПокупателя/Forms/ФормаСписка/Ext/Form.xml", "form_name": "ФормаСписка"}
        lists |= {"module_path": lists["file"].replace(".xml", "/Module.bsl"), "commands": [], "handlers": [event]}
        lists["attributes"] = [table]
        items = [
            {"category": "Catalogs", "object_name": "Контрагенты", "item_name": n}
            for n in ("Розница", "Служебный", "РозничныйПокупатель")
        ]
        area = {"region": "Публичные", "line": 1, "end_line": 35, "totals": {"methods": 3, "exports": 3}}
        path = next(p for p, x in rows.SEEN.items() if len(x) > 1)
        node = {
            "name": "НикемНеВызывается",
            "target_hint": None,
            "callers": [],
            "meta": {"exact_rows": 0, "fallback_rows": 0},
        }
        tree = {"root": node["name"], "direction": "callers", "depth": 2, "visited": 1, "tree": [node]}
        for tool, args, good, *wrong in (
            ("parse_form", {"object_name": "Контрагенты"}, forms, forms[1:], [], None, *([forms[0], {**forms[1], k: []}] for k in ("handlers", "attributes")), *([forms[0], {**forms[1], "handlers": [{**event, k: "чужое"}]}] for k in ("element_type", "data_path", "scope"))),
            ("parse_form", {"object_name": "Контрагенты", "form_name": "ФормаЭлемента"}, forms[1:], [], forms),
            ("parse_form", {"object_name": "Контрагенты", "handler": "НетТакого"}, [], forms),
            ("parse_form", {"object_name": "Контрагенты", "handler": "ПриОткрытии"}, forms, forms[1:], [{**forms[0], "attributes": []}, forms[1]]),
            ("parse_form", {"object_name": "ЗаказПокупателя", "form_name": "ФормаСписка"}, [lists], *([{**lists, "attributes": [{**table, k: x}]}] for k, x in (("main", False), ("main_table", "Document.Оплата"), ("query_text", "")))),
            ("find_predefined", {"object_name": "Контрагенты"}, items[:2], items[1:], [*items, items[0]]),
            ("get_module_outline", {"path": path, "include_methods": False}, {"path": path, "outline": [area]}, {"path": path, "outline": []}, {}),
            ("find_call_hierarchy", {"name": "НикемНеВызывается"}, tree, {**tree, "visited": 2}, {**tree, "tree": []}, {**tree, "tree": [{**node, "name": "Прямо"}]}, {**tree, "tree": [{**node, "meta": {"exact_rows": 1, "fallback_rows": 0}}]}),
            ("find_definition", {"name": "Курс"}, {"name": "Курс"}, {"name": "Прямо"}),
        ):  # fmt: skip
            for v, ok in ((good, True), *((x, False) for x in wrong)):
                with self.subTest(tool, v=v):
                    self.assertEqual(sweep.look(Answer(tool, args, "cf", json.dumps(v)), {}) == ([], []), ok)

    def test_no_filter_hides_a_lost_row(self) -> None:
        """Строки под отбором посчитаны по файлам. Порядок, если он не обещан, любой: он зависит от диска."""
        job, word = "ScheduledJobs/ОчисткаВерсий.xml", {"pattern": "Пересчитать"}
        hits = lambda p, *lines: [{"file": p, "line": n, "text": rows.line_of(p, n).strip()} for n in lines]  # noqa: E731
        launch, near = hits(effects.CALLS, 2, 6, 7, 12, 16, 17, 29), hits(effects.USES, 22) + hits(effects.PRICES, 11)
        about = lambda p, **kw: {"module_path": p, "category": rows.owner(p)[0], "object_name": rows.owner(p)[1], **kw}  # noqa: E731
        area = lambda n, a, b: about(effects.DOC_MODULE, name=n, line=a, end_line=b)  # noqa: E731
        module = lambda p: {"path": p, "category": rows.owner(p)[0], "object_name": rows.owner(p)[1]}  # noqa: E731
        note = {"ts_name": None, "attr_name": "Комментарий", "attr_kind": "attribute", "attr_type": ["String"]}
        field = lambda k, n: {"category": k, "object_name": n, **note}  # noqa: E731
        rise = lambda n: {"name": n, "event": "BeforeWrite"}  # noqa: E731
        for tool, args, key, good, alien in (
            ("grep", word, "", launch + near + hits(job, 3), hits(effects.CALLS, 1)),
            ("grep", {**word, "path": "CommonModules/Запуск"}, "", launch, hits(job, 3)),
            ("git_search", {**word, "exclude_path": "CommonModules/Запуск"}, "results", near + hits(job, 3), launch),
            ("git_search", {**word, "file_types": "bsl"}, "results", launch + near, hits(job, 3)),
            ("git_search", {**word, "mode": "files"}, "results", [{"file": p} for p in (effects.CALLS, effects.USES, effects.PRICES, job)], [{"file": effects.COMMON}]),
            ("git_search", {"pattern": "цены.пересчитать()", "ignore_case": True}, "results", launch[:1] + launch[1:2] + hits(effects.CALLS, 16, 17, 21, 29), launch[2:3]),
            ("git_search", {"pattern": "Цены[.]Пере.+[(]Т", "regex": True}, "results", launch[2:3], launch[:1]),
            ("safe_grep", {**word, "name_hint": "Запуск"}, "results", launch, near),
            ("find_callers", {"proc_name": "ОкруглитьСумму"}, "", [{"file": p, "line": n} for p, _, n in sorted(effects.CALLERS["ОкруглитьСумму"][1])], launch),
            ("find_module", {"name": "цены", "category": "CommonModules"}, "", [module(p) for p in (effects.PRICES, "../ext/CommonModules/др_Цены/Ext/Module.bsl")], [module(effects.CALLS)]),
            ("find_attributes", {"name": "Комментарий"}, "", [field(*x) for x in (("ChartsOfAccounts", "Хозрасчетный"), ("InformationRegisters", "ЦеныНоменклатуры"))], [field("Documents", "Оплата")]),
            ("find_event_subscriptions", {"event_filter": "BeforeWrite"}, "", [rise("ПередЗаписьюЗаказа"), rise("ПередЗаписьюЦен")], [rise("ПриЗаписиВладельца")]),
            ("search_regions", {"query": "Ы"}, "", [area("ОбработчикиСобытий", 1, 19), area("СлужебныеПроцедуры", 21, 28), about(effects.PRICES, name="ПрограммныйИнтерфейс", line=1, end_line=23), about(effects.TRICKY, name="Публичные", line=1, end_line=35)], []),
        ):  # fmt: skip
            for got, ok in (
                (good, True),
                (good[::-1], tool not in ("safe_grep", "find_module")),
                (good[1:], False),
                (good[:-1], False),
                ([*good, good[0]], False),
                *([([*good, alien[0]], False)] if alien else []),
            ):
                with self.subTest(tool, args=args, rows=len(got)):
                    v = {key: got, "returned": len(got)} if key else got
                    a = Answer(tool, args, "cf", json.dumps(v))
                    self.assertEqual(sweep.look(a, {}) == ([], []), ok, sweep.look(a, {}))

    def test_calls_search_and_profile_are_complete(self) -> None:
        """Счётчики в ответе верны, а строки не хватает: дерево вызовов, общий поиск, карточка документа, свои методы."""
        who = [dict(zip(("file", "caller_name", "line"), x)) for x in effects.CALLERS["ОкруглитьСумму"][1]]
        node = {"name": "ОкруглитьСумму", "target_hint": None}
        node["callers"] = [{**x, "module_path": x["file"], "level": 1} for x in who]
        # не вызовы, а привязки: своё задание, перехват в расширении, чужое задание
        ties = [
            ({"file": f"ScheduledJobs/{x}.xml", "line": None}, x == "ЗагрузкаКурсов")
            for x in ("ЗагрузкаКурсов", "ОчисткаВерсий")
        ]
        ties.append(({"file": f"../ext/{effects.COMMON}", "line": 1}, True))
        ties = [({**x, "caller_name": "", "call_kind": "other"}, ok) for x, ok in ties]
        found = []
        for k, n in (("Catalogs", "Склады"), ("Constants", "ОсновнойСклад"), ("FunctionalOptions", "ВестиСклады"), ("AccumulationRegisters", "ТоварыНаСкладах")):  # fmt: skip
            about = {"object_name": n, "path": f"{k}/{n}.xml"}
            detail = {"category": k, "object_name": n, "synonym": rows.MODEL[k, n].syn, "file": about["path"]}
            found.append({"source_type": "object", **about, "path_kind": "metadata", "detail": detail})
        mine = [{"path": f"../ext/{effects.COMMON}", "custom_procedures": [{"name": "др_ОкруглитьСумму"}]}]
        custom = {"object_name": "ОбщегоНазначения", "custom_prefixes": ["др_"]}
        less = lambda k, x: {**PROFILE, k: (*PROFILE[k][:2], x)}  # noqa: E731
        order, roles = {"name": ORDER}, PROFILE["roles"][2]
        keys = (
            "object_name",
            "target_method",
            "target_method_line",
            "annotation",
            "extension_name",
            "extension_purpose",
        )
        over = dict(zip((*keys, "extension_method", "ext_line", "module_type", "extension_file"), OVERRIDE[0]))
        named, job = {"method_name": over["target_method"]}, "ScheduledJobs/ОчисткаВерсий.xml"
        where = {"pattern": "Пересчитать", "path": "ScheduledJobs"}
        place = {"file": job, "line": 3, "text": rows.line_of(job, 3)}
        direct = {"name": "ПередЗаписьюЗаказа", "event": "BeforeWrite", "scope": "exact", "matched_via": "type"}
        direct |= {"matched_types": ["DocumentObject.ЗаказПокупателя"], "matched_sets": []}
        by_set = {"name": "ПриЗаписиВладельца", "event": "BeforeDelete", "scope": "set", "matched_via": "set"}
        by_set |= {"matched_types": [], "matched_sets": ["DefinedType.Владелец"]}
        for tool, args, v, ok in (
            ("find_call_hierarchy", {"name": node["name"], "depth": 1}, {"tree": [node]}, True),
            ("find_call_hierarchy", {"name": node["name"], "depth": 1, "direction": "callers"}, {"tree": [{**node, "callers": node["callers"][1:]}]}, False),
            ("find_call_hierarchy", {"name": node["name"], "depth": 1}, {"tree": [{**node, "callers": [{**x, "level": 2} for x in node["callers"]]}]}, False),
            ("find_call_hierarchy", {"name": node["name"], "depth": 1}, {"tree": [{**node, "target_hint": effects.COMMON}]}, False),
            ("find_callers_context", {"proc_name": node["name"]}, {"callers": who[::-1]}, True),
            ("find_callers_context", {"proc_name": node["name"]}, {"callers": who[1:]}, False),
            ("find_callers_context", {"proc_name": node["name"], "limit": 1}, {"callers": who[1:2]}, True),
            ("find_callers_context", {"proc_name": node["name"], "limit": 1}, {"callers": []}, False),
            *(("find_callers_context", {"proc_name": node["name"]}, {"callers": [*who, x]}, ok) for x, ok in ties),
            ("find_callers_context", {"proc_name": node["name"], "limit": 2}, {"callers": [ties[0][0], who[0]]}, True),
            ("find_callers_context", {"proc_name": node["name"], "limit": 2}, {"callers": [ties[0][0]]}, False),
            *(("find_callers", {"proc_name": node["name"]}, [*who, x], x["file"] == ties[0][0]["file"]) for x, _ in ties),
            ("search", {"query": "склад", "scope": "objects"}, found, True),
            ("search", {"query": "склад", "scope": "objects"}, found[1:], False),
            ("search", {"query": "склад", "scope": "objects"}, [*found, {**found[0], "source_type": "region"}], False),
            ("search", {"query": "склад", "scope": "objects"}, [found[1], *found[1:]], False),
            *(("search", {"query": "склад", "scope": "objects"}, [{**found[1], k: found[0][k]}, *found[1:]], False) for k in ("object_name", "path")),
            *(("search", {"query": "склад", "scope": "objects"}, [{**found[0], k: found[1][k]}, *found[1:]], False) for k in ("object_name", "path")),
            ("search", {"query": "склад", "limit": 3}, found[1:], True),
            ("search", {"query": "склад", "scope": "objects"}, [{**found[0], "path_kind": "bsl"}, *found[1:]], False),
            ("search_objects", {"query": "ВестиСклады"}, [found[2]["detail"]], True),
            ("search_objects", {"query": "ВестиСклады"}, [{**found[2]["detail"], "synonym": ""}], False),
            ("find_event_subscriptions", {"object_name": "ЗаказПокупателя"}, [direct, by_set], True),
            ("find_event_subscriptions", {"object_name": "ЗаказПокупателя"}, [direct, {**by_set, "scope": "exact"}], False),
            ("find_event_subscriptions", {"object_name": "ЗаказПокупателя"}, [{**direct, "matched_via": "set"}, by_set], False),
            ("git_search", where, {"results": [place]}, True),
            ("git_search", where, {"results": [{**place, "text": "Пересчитать"}]}, False),
            ("get_overrides", named, {"overrides": [over]}, True),
            ("get_overrides", named, {"overrides": []}, False),
            ("get_overrides", named, {"overrides": [{**over, "target_method_line": 3}]}, False),
            ("find_ext_overrides", {"object_name": "Цены"}, {"overrides": [over]}, False),
            ("find_custom_modifications", custom, {"modifications": mine, "prefixes_used": ["др_"]}, True),
            ("find_custom_modifications", custom, {"modifications": [], "prefixes_used": ["др_"]}, False),
            ("find_custom_modifications", custom, {"modifications": mine, "prefixes_used": []}, False),
            ("get_object_profile", order, PROFILE, True),
            ("get_object_profile", order, less("roles", roles[1:]), False),
            ("get_object_profile", {**order, "limit": 1}, less("roles", roles[:1]), False),
            ("get_object_profile", {**order, "limit": 1}, {k: (*x[:2], x[2][:1]) for k, x in PROFILE.items()}, True),
            ("get_object_profile", {**order, "limit": 1}, {k: (*x[:2], x[2][:k != "modules"]) for k, x in PROFILE.items()}, False),
            ("get_object_profile", {**order, "sections": ["роли"]}, {"roles": PROFILE["roles"]}, True),
            ("get_object_profile", {**order, "sections": ["роли"]}, {}, False),
            ("get_object_profile", {**order, "sections": ["роли"]}, PROFILE, False),
        ):  # fmt: skip
            with self.subTest(tool, args=args), mock.patch.object(narrow, "_profile", lambda v: v):
                a = Answer(tool, args, "cf", "{}")
                a.v = v
                self.assertEqual(narrow.narrow(a, {}) == [], ok, narrow.narrow(a, {}))

    def test_found_files_come_in_any_order(self) -> None:
        """Файлы показаны в порядке диска, а max_files оставляет любые из них. Остальное в ответе обещано точно."""
        word, two = {"pattern": "ВФоне"}, {"pattern": "НикемНеВызывается|ВФоне"}
        use, price = (
            (effects.USES, 21, "Процедура ВФоне() Экспорт"),
            (effects.PRICES, 20, "Процедура НикемНеВызывается() Экспорт"),
        )
        block = lambda p, n, x: f"  {p} (1 matches):\n    L{n}: {x}"  # noqa: E731
        head, a, b = "2 matches in 2 files:", block(*use), block(*price)
        cases = [("grep_summary", two, "\n\n".join(x), ok) for x, ok in (
            ((head, a, b), True), ((head, b, a), True), ((head, a), False), ((head, a, b, b), False), (("2 matches in 3 files:", a, b), False),
            ((head, a, b.replace("L20", "L21")), False), ((head, a, b.replace("Цены", "Запуск")), False), ((head, a.replace("(1", "(2"), b), False),
        )]  # fmt: skip
        whole = lambda p: "\n".join(f"{n} | {x}" for n, x in enumerate(rows.TEXTS[p].rstrip("\n").split("\n"), 1))  # noqa: E731

        def read(text: Any, note: str, *found: tuple[str, int, str]) -> dict:
            matches = {p: [{"file": p, "line": n, "text": x}] for p, n, x in found}
            return {"matches": matches, "files": {p: text(p) for p in matches}, "summary": note}

        near = lambda p: "\n".join(f"L{n}: {rows.line_of(p, n)}" for n in (20, 21, 22))  # noqa: E731
        both, one = "2 matches in 2 files", "2 matches in 2 files (showing 1, 1 more)"
        cases += [("grep_read", args, v, ok) for args, v, ok in (
            (two, read(whole, both, use, price), True), (two, read(whole, both, price, use), True), (two, read(whole, both, use), False),
            ({**two, "max_files": 1}, read(whole, one, use), True), ({**two, "max_files": 1}, read(whole, one, price), True),
            ({**two, "max_files": 1}, read(whole, both, use), False), ({**two, "max_files": 1}, read(whole, one), False),
            ({**two, "max_files": 1}, read(whole, one, use, price), False), ({**two, "max_files": 1}, read(near, one, use), False),
            ({**word, "context_lines": 1}, read(near, "1 matches in 1 files", use), True),
            ({**word, "context_lines": 1}, read(lambda p: near(p)[:-20], "1 matches in 1 files", use), False),
            ({**word, "context_lines": 1}, read(whole, "1 matches in 1 files", use), False),
        )]  # fmt: skip
        self.assertEqual(names.value("\n\n".join((head, a, b))), names.value("\n\n".join((head, b, a))))
        for tool, args, v, ok in cases:
            with self.subTest(tool, args=args, v=str(v)[:300]):
                got = sweep.look(Answer(tool, args, "cf", json.dumps(v)), {})
                self.assertEqual(got == ([], []), ok, got)

    def test_cut_answer_is_a_part_of_the_full_one(self) -> None:
        """Ответ с limit сверяется с ответом на тот же вызов без него: записи те же, и ни одна не повторена."""
        row = lambda n, **kw: {"target": n, "reason": "method_missing", **kw}  # noqa: E731
        every = {"issues": [row("А"), row("Б"), row("Б", reason="другая")], "total": 3, "shown": 3}
        cut = lambda *x, **kw: {**every, "issues": [*x], "shown": len(x), "truncated": True, **kw}  # noqa: E731
        for part, ok in (
            (cut(row("А"), row("Б")), True),
            (cut(row("А", score=1), row("Б")), True),
            (cut(row("А"), row("А")), False),
            (cut(row("А"), row("В")), False),
            (cut(row("А"), row("А", reason="другая")), False),
            (cut(row("А"), row("Б"), total=4), False),
            (cut(row("А")), False),
            (cut(row("А"), row("Б"), row("Б", reason="другая")), False),
        ):
            with self.subTest(part):
                self.assertEqual(sweep.beyond(part, every, {"limit": 2}) == [], ok)
                self.assertEqual(sweep.beyond(part, every["issues"], {"limit": 2}) == [], ok and part["total"] == 3)
        rights = {"roles": [{"role_name": "Менеджер", "rights": ["Read", "Edit"], "matched_objects": ["а", "б"]}]}
        for wrong, args, ok in (
            ({"matched_objects": []}, {"details_limit": 0}, True),
            ({"matched_objects": [], "rights": ["Read"]}, {"details_limit": 0}, False),
            ({"matched_objects": ["а"]}, {"details_limit": 0}, False),
            ({"rights": ["Read"]}, {"limit": 1}, False),
        ):
            with self.subTest(wrong, args=args):
                part = {"roles": [{**rights["roles"][0], **wrong}]}
                self.assertEqual(sweep.beyond(part, rights, args) == [], ok)
        for part, args, ok in (
            (["б", "в"], {"offset": 1}, True),
            (["в"], {"offset": 1}, False),
            ([], {"offset": 9}, True),
        ):
            self.assertEqual(sweep.beyond(part, ["а", "б", "в"], args) == [], ok)
        lab = Lab([])
        lab.stands["cf"] = mock.Mock()
        lab.stands["cf"].session.show = lambda e: json.dumps([{"role_name": "Чужая" if "limit" in e else "Менеджер"}])
        lab.call("find_roles", {"object_name": "Склады", "details_limit": 0})
        sweep.known_names(lab)
        self.assertEqual([c["id"] for c in lab.checks if c["status"] == "fail"], ["rows.find_roles"])

    def test_counted_lines_are_compared_with_the_files(self) -> None:
        """Список файлов обрезан и по сумме не сходится, поэтому каждая его строка сверяется с самим файлом."""
        size = {
            p: sum("экспорт" in x.lower() for x in rows.TEXTS[p].split("\n")) for p in rows.METHODS if p in rows.FILES
        }
        size = {p: n for p, n in size.items() if n}
        kinds = Counter()
        for p, n in size.items():
            kinds[rows.owner(p)[0]] += n
        first = lambda x, key: [{key: k, "count": n} for k, n in sorted(x.items(), key=lambda x: (-x[1], x[0]))[:2]]  # noqa: E731
        good = {"top": first(size, "file"), "groups": first(kinds, "key"), "extensions_included": False}
        good |= {"occurrences": sum(size.values()), "files_matched": len(size)}
        one, two = good["top"]
        for v, ok in (
            (good, True),
            ({**good, "top": [two, one]}, False),
            ({**good, "top": [one]}, False),
            ({**good, "top": [one, one]}, False),
            ({**good, "top": [one, {**two, "count": two["count"] + 1}]}, False),
            ({**good, "groups": good["groups"][:1]}, False),
            ({**good, "groups": [{"key": "Documents", "count": 1000}]}, False),
            ({**good, "occurrences": good["occurrences"] + 1}, False),
            ({**good, "files_matched": len(size) + 1}, False),
        ):
            answer = Answer("count_matches", {"pattern": "Экспорт", "top": 2}, "cf", json.dumps(v))
            with self.subTest(v):
                self.assertEqual(sweep.look(answer, {}) == ([], []), ok)
        for word, flag, ok in (("Deny", False, True), ("Deny", True, False), ("Allow", True, False)):
            v = {"document": "Черновик", "posting": word, "is_postable": flag}
            answer = Answer("find_register_movements", {"document_name": "Черновик"}, "cf", json.dumps(v))
            self.assertEqual(sweep.look(answer, {}) == ([], []), ok)

    def test_twin_is_described_right(self) -> None:
        """Из двух одноимённых объектов назван один: это известная ошибка, а сведения о нём всё равно сверяются."""
        cid, want = "kind.twins.get_object_modules", checks.TWIN["get_object_modules"]
        both = "!ValueError: ChartsOfAccounts/Хозрасчетный или AccountingRegisters/Хозрасчетный"
        for got, status in (
            (want, ("fail", "pass")),
            ({**want, "totals": {**want["totals"], "methods": 2}}, ("fail", "fail")),
            ({}, ("fail", "fail")),
            ("!сбой", ("fail", "fail")),
            (both, ("pass", "pass")),
        ):
            with self.subTest(got):
                found = self.replay(checks.objects, {("cf", "get_object_modules"): got})
                self.assertEqual((found[cid], found[cid + ".сведения"]), status)

    def test_answer_of_another_shape_does_not_stop_the_section(self) -> None:
        """Один ответ сменил форму: не прошла его проверка с названием вызова, остальные проверки раздела выполнились."""
        steps = {checks.modules: "extract_procedures", checks.calls: "find_callers_context", whole: "extract_queries"}
        steps |= {checks.objects: "get_object_full_structure", checks.references: "find_code_usages"}
        steps |= {checks.text: "safe_grep", checks.parity: "find_xdto_packages", checks.silent: "parse_form"}
        for step, tool in steps.items():
            full = set(self.replay(step, {}, **{tool: {}}))
            for wrong in (
                5,
                "текст",
                [1],
                [None],
                [[]],
                True,
                {"a": 1},
                {"callers": [{}], "usages": [{}], "results": 1},
            ):
                with self.subTest(step.__name__, wrong=wrong):
                    found = self.replay(step, {("cf", tool): wrong}, **{tool: {}})
                    self.assertEqual({x for x in full if not x.endswith((".лишние", ".остальные"))} - set(found), set())

    def test_answer_that_admits_its_gaps(self) -> None:
        """Исправили ответ по индексу, а без индекса он предупреждает о неполноте: проверка проходит, а не пропадает."""
        full = {"object": "Task.ЗадачаИсполнителя", "references": [{"used_in": "а"}, {"used_in": "б"}]}
        for live, want in (({"partial": True}, "pass"), ({"partial": False}, "fail")):
            less = {**full, "references": full["references"][:1], **live}
            answers = {("cf", "find_references_to_object"): full, ("cf-live", "find_references_to_object"): less}
            found = self.replay(checks.parity, answers, find_references_to_object={})
            self.assertEqual({x for i, x in found.items() if i.startswith("same.cf-live.")}, {want})

    def test_kinds_of_a_defined_type(self) -> None:
        """Состав определяемого типа можно назвать и видами типов: ссылка или объект."""
        kinds = ["CatalogRef.Контрагенты", "CatalogObject.Контрагенты", "DocumentObject.ЗаказПокупателя", "String"]
        for types, want in (
            (["Catalog.Контрагенты", "Catalog.Контрагенты", ORDER, "String"], "pass"),
            (kinds, "pass"),
            ([f"cfg:{x}" for x in kinds[:3]] + ["xs:string"], "pass"),
            (kinds[1:], "pass"),
            (kinds[2:], "fail"),
            ([*kinds[:2], "DocumentRef.ЗаказПокупателя", "String"], "fail"),
        ):
            v = {"name": "Владелец", "types": types, "path": "DefinedTypes/Владелец.xml"}
            found = self.replay(whole, {("cf", "find_defined_types"): v}, find_defined_types={})
            self.assertEqual(found, {"whole.types": want}, types)

    def test_new_flag_in_the_summary_of_the_index(self) -> None:
        for more, want in (({}, "pass"), ({"has_embeddings": False}, "pass"), ({"has_synonyms": False}, "fail")):
            found = self.replay(whole, {("cf", "get_index_info"): INFO | more}, get_index_info={})
            self.assertEqual(found, {"whole.index": want}, more)

    def test_known_error_repeated_twice(self) -> None:
        """Одной строки может не быть, это известно. Второй такой же быть обязано."""
        for got, lost in ((["а", "а"], []), (["а"], []), ([], ["нет строки: а"])):
            self.assertEqual(narrow.odd_rows(narrow.Need(got, ["а", "а"], None, ["а"])), lost)

    def test_rows_that_a_fix_brings(self) -> None:
        """Описанная ошибка исправлена сначала только в ответе по индексу. Стенды разошлись, но это не поломка."""
        item = {"object_name": "Контрагенты", "item_name": "Розница", "item_code": "000000001", "is_folder": True}
        inner = {**item, "item_name": "РозничныйПокупатель", "is_folder": False}
        about = {"category": "ChartsOfAccounts", "object_name": "Хозрасчетный", "ts_name": None}
        attr = {**about, "attr_name": "Комментарий", "attr_type": ["String"], "attr_kind": "attribute"}
        flag = {**attr, "attr_name": "Количественный", "attr_type": ["Boolean"]}
        form = {"form_name": "ФормаДокумента", "handlers": []}
        hit = {"source_type": "attribute", "text": "Поле", "detail": attr}
        call = {"file": effects.CALLS, "line": 2, "text": "Цены.Пересчитать();"}
        for tool, row, new in (
            ("find_predefined", item, inner),
            ("find_attributes", attr, flag),
            ("find_attributes", attr, {**attr, "attr_name": "др_Поле"}),
            ("parse_form", form, {**form, "form_name": "др_Форма"}),
            ("search", hit, {**hit, "detail": flag}),
            ("find_callers", call, {**call, "file": "ScheduledJobs/ЗагрузкаКурсов.xml", "line": None}),
        ):
            wrong = json.dumps(new, ensure_ascii=False).replace("др_", "").replace("Покупатель", "")
            wrong = json.loads(wrong.replace(".xml", ".bsl"))
            wrong = {**wrong, "attr_type": ["String"]} if new is flag else wrong
            wrong |= {"detail": {**flag, "attr_type": ["String"]}} if tool == "search" else {}
            for more, ok in (([], True), ([new], True), ([wrong], False)):
                with self.subTest(tool, more=more):
                    answers = {("cf", tool): [row, *more], ("edt", tool): [row], ("cf-live", tool): [row]}
                    found = self.replay(checks.parity, answers, **{tool: {}})
                    self.assertEqual("fail" not in found.values(), ok, found)
        tree = [{**item, "children": [inner]}]
        found = self.replay(
            checks.parity, {("cf", "find_predefined"): tree, ("edt", "find_predefined"): [item]}, find_predefined={}
        )
        self.assertEqual(found["same.edt.find_predefined(object_name='Контрагенты')"], "pass")
        for more, want in (([], "pass"), ([flag], "pass"), ([{**flag, "attr_type": ["String"]}], "fail")):
            card = [{"name": x["attr_name"], "type": x["attr_type"]} for x in (attr, *more)]
            answers = {("cf", "find_attributes"): [attr, *more]}
            answers |= {("cf", "get_object_full_structure"): {**about, "attributes": card}}
            found = self.replay(checks.objects, answers)
            for part in ("структура", "реквизиты"):
                self.assertEqual(found[f"kind.ChartOfAccounts.{part}.Хозрасчетный"], want, more)

    def test_empty_everywhere_is_not_agreement(self) -> None:
        cid = "same.edt.find_predefined(object_name='Контрагенты')"
        for cf, edt, want in (([], [], "skip"), ([], [{"name": "А"}], "fail"), ([{"name": "А"}], [], "fail")):
            with self.subTest(cf=cf, edt=edt):
                answers = {("cf", "find_predefined"): cf, ("edt", "find_predefined"): edt}
                self.assertEqual(self.replay(checks.parity, answers, find_predefined={})[cid], want)

    def test_new_field_next_to_a_known_error(self) -> None:
        """В выгрузке состав пакета пуст, это известно. Новое поле в составе у EDT вместе с этим не ошибка."""
        cid, row = "same.edt.find_xdto_packages()", {"name": "ФорматОбмена", "namespace": "http://example.org/exchange"}
        fresh = [{**x, "namespace": row["namespace"]} for x in flaws.PACKAGE]
        for types, want in ((flaws.PACKAGE, "pass"), (fresh, "pass"), (fresh[1:], "fail"), ([], "fail")):
            with self.subTest(types):
                answers = {("cf", "find_xdto_packages"): [{**row, "types": []}]}
                answers |= {("edt", "find_xdto_packages"): [{**row, "types": types}]}
                self.assertEqual(self.replay(checks.parity, answers, find_xdto_packages={})[cid], want)

    def test_unknown_name_is_named_in_the_refusal(self) -> None:
        for got, want in (([], "pass"), ("!ValueError: 'НетТакого' не найден", "pass"), ("!ValueError: сбой", "fail")):
            found = self.replay(checks.negative, {("cf", "find_module"): got}, find_module={})
            self.assertEqual(found["unknown.find_module"], want)

    def test_ignored_parameter_and_lost_answer(self) -> None:
        """Проверка параметра не проходит, если параметр не подействовал и если ответ опустел."""
        flat = "Documents\n├── ЗаказПокупателя.xml\n├── Оплата.xml\n└── Черновик.xml"
        deep = flat + "\nФормаДокумента.xml"
        few, every = ([{"object_name": n} for n in x] for x in (["ЗаказПокупателя"], ["ЗаказПокупателя", "Склады"]))
        three = [{"line": n} for n in (3, 4, 13)]
        mine, other = ({"callers": [], "_meta": {"target_key": k}} for k in ("CommonForms/ФормаВопроса", "Другая"))
        way = {"found": True, "_meta": {"to_key": "CommonModules/Цены"}}
        seven, eight = {"occurrences": 7}, {"occurrences": 8}
        cases = [  # верная пара ответов и ответ, который приходит, когда параметр не действует
            ("tree", "max_depth", flat, deep, deep),
            ("search_objects", "query", few, every, every),
            ("help", "task", "find_callers(…)", "help('find_callers')", "help('find_callers')"),
            ("find_callers", "module_hint", three, three[2:], three),
            ("find_callers", "module_hint", three, None, three),  # незнакомый модуль отвергнут
            ("find_callers_context", "module_hint", mine, other, other),
            ("find_path", "to_hint", way, {"found": False}, way),
            ("get_overrides", "method_name", {"total": 1}, {"total": 0}, {"total": 1}),
            ("count_matches", "ignore_case", seven, eight, eight),
        ]
        two = [("find_scheduled_jobs", "name", [], [{"name": "ЗагрузкаКурсов"}])]
        two += [(t, "name", [], [{"name": "Обмен"}]) for t in ("find_http_services", "find_web_services")]
        two += [("find_xdto_packages", "name", [], [{"name": "ФорматОбмена"}])]
        two += [("find_functional_options", "include_code", {"code_total": 0}, {"code_total": 1})]
        two += [(t, "max_depth", {"found": False}, {"found": True}) for t in ("find_path", "find_data_path")]
        two += [("find_data_path", "kinds", {"found": False}, {"found": True})]
        two += [(t, "object_name", {"total": 0}, {"total": 1}) for t in ("get_overrides", "find_ext_overrides")]
        two += [("find_unresolved_calls", p, {"total": 0}, {"total": 2}) for p in ("layer", "reasons")]
        two += [("find_common_modules", "flag", {"total": 0}, {"total": 7})]
        tests = [(t, p, (a, b), (free, free), (type(a)(), b)) for t, p, a, b, free in cases]
        for tool, param, right, *wrong in tests + [(t, p, (a, b), (b, b), (a, a)) for t, p, a, b in two]:
            e = next(x for x in effects.EFFECTS if x[:2] == (tool, param))
            for got, want in [(right, "pass")] + [(x, "fail") for x in wrong]:
                with self.subTest(f"{tool}.{param}", got=got):
                    lab = Lab([])
                    lab.try_("п", "", lambda _, e=e, got=got: e.test(*got), Answer(tool, {}, "cf", "[]"))
                    self.assertEqual(lab.checks[0]["status"], want)
        for tool, param, *_ in two:  # одно значение даёт пусто, другое - строки
            self.assertIn(param, next(x for x in effects.EFFECTS if x[:2] == (tool, param)).rest)
        both = [(x.tool, x.param, x.rest) for x in effects.EFFECTS if x.param in x.rest]  # второй ответ сверен целиком
        part = [(t, p) for t, p, rest in both if (t, rest) not in [(x[2], x[3]) for x in WHOLE]]
        other = [("find_callers", "module_hint"), ("find_path", "to_hint"), ("find_scheduled_jobs", "name")]
        self.assertEqual(sorted(part), [*other, ("get_overrides", "method_name")], "там и строки другие")
        every = [{"module_name": o.name} for o in rows.m.OBJECTS if o.kind == "CommonModule"]
        for near, want in ((every, "pass"), (every[1:], "fail")):
            got = lambda args, near=near: {"total": len(every), "modules": near if args else every}  # noqa: E731
            found = self.replay(whole, {("cf", "find_common_modules"): got}, find_common_modules={})
            self.assertEqual(found, {"whole.modules": "pass", "whole.modules.flag": want})
        unseen = {("find_functional_options", "limit"), ("get_overrides", "limit")}
        unseen |= {("find_register_movements", "posting_calls_offset")}  # на эталоне с ними и без них ответ один
        self.assertLessEqual(unseen, {(t, p) for t, args in checks.PROFILE for p in args})
        self.assertFalse((unseen | {("find_event_subscriptions", "custom_only")}) & {x[:2] for x in effects.EFFECTS})

    def test_known_foreign_caller_hides_no_other(self) -> None:
        """Лишний вызов из «ОдноимённыйПараметр» известен. Он один, на своей строке, и других лишних нет."""
        row = lambda n, line, **kw: {"file": effects.CALLS, "caller_name": n, "line": line, "call_kind": "call", **kw}  # noqa: E731
        known, cid = row("ОдноимённыйПараметр", 29), "calls.cf.Пересчитать"
        for got, want in (
            ([], ("pass", "pass")),
            ([known], ("fail", "pass")),
            ([{**known, "edge_exact": False}], ("pass", "pass")),
            ([{**known, "line": 30}], ("fail", "fail")),
            ([{**known, "call_kind": "чужой"}], ("pass", "fail")),
            ([known, known], ("fail", "fail")),
            ([known, row("Курс", 5)], ("fail", "fail")),
        ):
            with self.subTest(got):
                found = self.replay(checks.calls, {("cf", "find_callers_context"): {"callers": got}})
                self.assertEqual((found[cid + ".лишние"], found[cid + ".остальные"]), want)

    def test_references_and_usages_are_compared_with_the_files(self) -> None:
        """Потеря, повтор с другим видом и чужой файл заметны, хотя счётчики ответа подогнаны под строки."""
        full = lambda ref, *kinds: [x._asdict() for x in refs.LINKS[ref] if not kinds or x.kind in kinds]  # noqa: E731
        uses = lambda ref, *kinds: [x._asdict() for x in refs.USED[ref] if not kinds or x.kind in kinds]  # noqa: E731
        store, unseen = (
            "Catalog.Склады",
            {"used_in": "Sequence.Партии.Dimension.Склад.Type", "path": "Sequences/Партии.xml"},
        )
        types = [x for x in full(store) if x["kind"] not in refs.INDEXED]
        for tool, key, args, stand, good in (
            ("find_references_to_object", "references", {"object_ref": store}, "cf", full(store)),
            ("find_references_to_object", "references", {"object_ref": "Справочник.Склады"}, "cf", full(store)),
            ("find_references_to_object", "references", {"object_ref": store, "kinds": ["attribute_type"]}, "cf", full(store, "attribute_type")),
            ("find_references_to_object", "references", {"object_ref": store}, "cf-live", types),
            ("find_code_usages", "usages", {"object_ref": store}, "cf", uses(store)),
            ("find_code_usages", "usages", {"object_ref": store, "kind": "query"}, "cf", uses(store, "query")),
        ):  # fmt: skip
            alien = {**good[0], "path": "Catalogs/Номенклатура.xml"}
            for got, ok in (
                (good, True),
                (good[::-1], True),
                (good[1:], False),
                (good[:-1], False),
                ([*good, good[0]], False),
                ([*good[1:], alien], False),
                ([*good[:-1], {**good[-1], "kind": "owner"}], False),
                ([*good, {**good[-1], "kind": "owner"}], False),
            ):
                with self.subTest(tool, args=args, stand=stand, got=got):
                    v = {"object": store, key: got, "total": len(got), "by_kind": dict(Counter(x["kind"] for x in got))}
                    self.assertEqual(sweep.look(Answer(tool, args, stand, json.dumps(v)), {}) == ([], []), ok)
        v = {"object": "Document.Склады", "usages": uses(store)}  # ответ о тёзке другого вида
        a = Answer("find_code_usages", {"object_ref": store}, "cf", json.dumps(v))
        self.assertNotEqual(sweep.look(a, {})[1], [])
        for limit, ok in ((1, True), (2, False)):
            a = Answer(
                "find_code_usages", {"object_ref": store, "limit": limit}, "cf", json.dumps({"usages": uses(store)[:1]})
            )
            self.assertEqual(narrow.narrow(a, {}) == [], ok)
        lost = {("cf", "find_references_to_object"): {"references": full("Constant.ОсновнойСклад")[1:]}}
        found = self.replay(checks.references, lost)
        self.assertEqual([found[f"ref.Constant.ОсновнойСклад.{x}"] for x in ("все", "лишние")], ["fail", "pass"])
        fixed = [*full(store), {**unseen, "kind": "attribute_type", "line": None}]  # известная ошибка исправлена
        for ref in (
            "Catalog.Контрагенты",
            "Document.ЗаказПокупателя",
        ):  # тип держит сам объект, ссылку можно не считать
            rest = full(ref)
            for n, ok in ((0, True), (1, True), (2, False)):
                a = Answer("find_references_to_object", {"object_ref": ref}, "cf", json.dumps({"references": rest}))
                self.assertEqual(narrow.narrow(a, {}) == [], ok, (ref, n))
                rest.remove(next(x for x in rest if n or x["used_in"] == "DefinedType.Владелец.Type"))
        for args, got, ok in (
            ({}, fixed, True),
            ({"limit": 2}, full(store)[:2], True),
            ({"limit": 2}, full(store)[:1], False),
            ({"include_code": True}, full(store), True),
        ):
            for code, right in ((uses(store), ok), (uses(store)[1:], ok and "include_code" not in args)):
                v = {"references": got, "code_usages": code}
                a = Answer("find_references_to_object", {"object_ref": store, **args}, "cf", json.dumps(v))
                self.assertEqual(narrow.narrow(a, {}) == [], right, args)

    def test_usage_check_does_not_pass_on_a_refusal(self) -> None:
        good = {"usages": [x._asdict() for x in refs.USED["Catalog.Договоры"]]}
        for got, want in ((good, "pass"), ({"usages": []}, "fail"), ("!сбой", "fail")):
            found = self.replay(checks.references, {("cf", "find_code_usages"): got})
            self.assertEqual(found["usage.Catalog.Договоры"], want)

    def test_promised_order(self) -> None:
        """Порядок, который обещает docs/HELPERS.md, и порядок внутри файла: у остальных ответов он может быть любым."""
        near = ("CommonModules/Цены.xml", "InformationRegisters/ЦеныНоменклатуры.xml", effects.PRICES)
        prices, sets = effects.PRICES, "InformationRegisters/ЦеныНоменклатуры/Ext/RecordSetModule.bsl"
        paths = lambda *x: [{"path": p} for p in x]  # noqa: E731
        both = paths(*(f"Catalogs/Контрагенты/Ext/{x}Module.bsl" for x in ("Object", "Manager")))
        things = [("Цены", ""), ("ЦеныНоменклатуры", ""), ("Прайс", "Все цены"), ("Прочее", "")]
        issues = [{"file": effects.CALLS, "line": n, "target": "А"} for n in (2, 9)]
        order = {"category": "Documents", "object_name": "ЗаказПокупателя", "outline": [], "orphan_methods": []}
        order["writers"] = [{"document": "ЗаказПокупателя"}]
        lines = [{"line": 1}, {"line": 9}]
        for tool, args, wrap, right in (
            ("find_files", {"name": "Цены.xml"}, "", [near[0], near[2]]),
            ("find_files", {"name": "Цены"}, "", [*near]),
            ("find_register_writers", {"register_name": "ТоварыНаСкладах"}, "declared_documents", ["ЗаказПокупателя", "Черновик"]),
            ("find_module", {"name": "Контрагенты"}, "", both),
            ("find_module", {"name": "Цены"}, "", paths(prices, "Catalogs/Контрагенты/Ext/ObjectModule.bsl")),
            ("find_module", {"name": "Цен"}, "", paths(prices, sets)),
            ("find_by_type", {}, "", paths(prices, sets, "../ext/CommonModules/др_Цены/Ext/Module.bsl")),
            ("search_objects", {"query": "Цены"}, "", [{"object_name": n, "synonym": x} for n, x in things]),
            ("find_unresolved_calls", {}, "issues", issues),
            ("find_unresolved_calls", {}, "issues", [issues[1], {**issues[0], "owner": "extension:Доработки"}]),
            ("find_exports", {}, "", lines),
            ("get_module_outline", {}, "outline", lines),
            ("get_module_outline", {}, "orphan_methods", lines),
            ("get_module_outline", {}, "outline", [{"line": 1, "children": [{"line": 2, "methods": lines}]}]),
        ):  # fmt: skip
            back = (
                json.loads(json.dumps(right).replace('"line": 9', '"line": 0'))
                if len(right) == 1
                else [*right[:-2], right[-1], right[-2]]
            )
            for got, ok in ((right, True), (back, False)):
                with self.subTest(tool, args=args, got=got):
                    a = Answer(tool, args, "cf", json.dumps({**order, wrap: got} if wrap else got))
                    rule = narrow.RULES.get(tool) or (lambda a, tool=tool: narrow.TABLES[tool].order(a, a.v))
                    self.assertEqual(rule(a) == [], ok)
        for tool, right in (("find_files", [*near]), ("find_by_type", paths(prices, sets))):
            a = Answer(tool, {"name": "Цены"}, "cf-live", json.dumps(right[::-1]))  # без индекса порядок задаёт диск
            self.assertEqual(narrow.find_files(a) if tool == "find_files" else narrow.TABLES[tool].order(a, a.v), [])

    def test_rules_read_fields_that_exist(self) -> None:
        """Правило с именем поля, которого в программе нет, всегда молчит."""
        source = "".join(p.read_text("utf-8") for p in (HERE.parents[1] / "src").rglob("*.py"))
        real = {x or y for x, y in re.findall(r"""["'](\w+)["']|\b(\w+) ?[=:]""", source)}
        self.assertTrue("orphan_methods" in real and "methods_without_region" not in real)
        self.assertEqual(names.FIELDS - real, set())
        for name in ("checks", "effects", "flaws", "names", "narrow", "refs", "rows", "sweep", "whole"):
            nodes = list(ast.walk(ast.parse((HERE / f"rlmmap/{name}.py").read_text("utf-8"))))
            keys = [n.slice for n in nodes if isinstance(n, ast.Subscript)]
            keys += [n.left for n in nodes if isinstance(n, ast.Compare)]
            keys += [n.args[0] for n in nodes if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "get"]
            read = {str(n.value) for n in keys if isinstance(n, ast.Constant)}
            read |= {x for n in nodes if isinstance(n, ast.Constant) and "_" in (x := str(n.value)).strip("_")}
            self.assertEqual({x for x in read if re.fullmatch(r"[a-z]+(_[a-z]+)*", x)} - real, set(), name)

    def test_row_about_another_object_is_noticed(self) -> None:
        """Ответ об объекте, у которого строк мало или нет: рядом появилась верная строка о другом."""
        cash = "Subsystems/Продажи/Subsystems/Розница/Subsystems/Касса.xml"
        calls = [{"file": p, "caller_name": who, "line": n} for p, who, n in narrow.GRAPH["Пересчитать"]]
        option, price = [{"name": "ВестиСклады"}], "ЦеныНоменклатуры"
        for tool, args, key, good, alien in (
            ("analyze_subsystem", {"name": "Касса"}, "subsystems", [{"file": cash}], {"file": "Subsystems/Продажи.xml"}),
            ("extract_queries", {"path": effects.USES}, "", [{"procedure": "ОстаткиПоСкладу"}], {"procedure": "ОбработатьЗаказ"}),
            ("find_functional_options", {"object_name": "Склады"}, "xml_options", option, option[0]),
            ("find_functional_options", {"object_name": "Использование"}, "xml_options", [], option[0]),
            ("find_register_writers", {"register_name": price}, "writers", [], {"document": "ЗаказПокупателя"}),
            ("find_register_writers", {"register_name": price}, "declared_documents", [], "Черновик"),
            ("find_callers_context", {"proc_name": "Пересчитать", "module_hint": "CommonModules/Цены"}, "callers", [], calls[0]),
        ):  # fmt: skip
            for got, ok in ((good, True), ([*good, alien], False), (good[1:], not good)):
                with self.subTest(tool, args=args, got=got):
                    v = {"writers": [], "declared_documents": [], key: got} if key else got
                    self.assertEqual(narrow.narrow(Answer(tool, args, "cf", json.dumps(v)), {}) == [], ok)
        asked = {"proc_name": "Пересчитать", "module_hint": "CommonModules/Цены"}
        a = Answer("find_callers_context", asked, "cf", json.dumps({"callers": calls}))
        self.assertEqual(narrow.narrow(a, {}), [], "подсказка стала понятной")
        for line, ok in ((4, True), (12, False)):  # в строке 12 вызван другой метод
            row = {"file": effects.ORDERS, "line": line}
            asked = {"proc_name": "ОкруглитьСумму", "module_hint": "НетТакогоМодуля"}
            self.assertEqual(narrow.narrow(Answer("find_callers", asked, "cf", json.dumps([row])), {}) == [], ok)

        def lists(v: dict[str, Any]) -> list[list]:
            """Все списки ответа, на любой глубине."""
            near = [x for x in v.values() if isinstance(x, dict)]
            return [x for x in v.values() if isinstance(x, list)] + [y for x in near for y in lists(x)]

        moves = {"code_registers": [], "declared_registers": [], "modules_scanned": []}
        flow = {"event_subscriptions": [], "related_scheduled_jobs": [], "print_forms": {"print_forms": []}}
        flow |= {"based_on": {"can_create_from_here": [], "can_be_created_from": []}, "register_movements": moves}
        draft = {
            **moves,
            "document": "Черновик",
            "posting": "Deny",
            "declared_registers": ["AccumulationRegister.ТоварыНаСкладах"],
        }
        for cid, tool, v in (
            ("flow.empty", "analyze_document_flow", flow),
            ("draft", "find_register_movements", draft),
        ):
            self.assertEqual(self.replay(whole, {("cf", tool): v}, **{tool: {}})[f"whole.{cid}"], "pass")
            for n in range(len(lists(v))):
                wrong = copy.deepcopy(v)
                lists(wrong)[n].append("лишнее")
                with self.subTest(cid, v=wrong):
                    self.assertEqual(self.replay(whole, {("cf", tool): wrong}, **{tool: {}})[f"whole.{cid}"], "fail")

    def test_answers_for_edt_are_checked_row_by_row(self) -> None:
        file = "Catalogs/Контрагенты/Контрагенты.mdo"
        line = next(
            n for n, x in enumerate(rows.EDT[file].split("\n"), 1) if "<owners>" in x or "CatalogRef.Договоры" in x
        )
        links = [x._asdict() for x in refs.LINKS["Catalog.Договоры"]]
        edt = lambda x: re.sub(r"/(\w+)\.xml$", r"/\1/\1.mdo", x["path"])  # noqa: E731
        good, *rest = [{**x, "path": edt(x), "line": None} for x in links]
        self.assertEqual(good["path"], file)
        good["line"] = line
        for wrong, ok in (
            ([good], True),
            ([], False),
            ([good, good], False),
            ([{**good, "path": "Catalogs/НетТакого/НетТакого.mdo"}], False),
            ([{**good, "path": "Catalogs/Контрагенты.xml", "line": None}], False),
            ([{**good, "line": line + 1}], False),
        ):
            with self.subTest(wrong):
                raw = json.dumps({"references": [*wrong, *rest]})
                a = Answer("find_references_to_object", {"object_ref": "Catalog.Договоры"}, "edt", raw)
                self.assertEqual(sweep.look(a, {}) == ([], []), ok, sweep.look(a, {}))

    def test_text_is_compared_line_by_line(self) -> None:
        body = "16 | Функция Курс(Знач Валюта) Экспорт\n17 | \tВозврат 1;\n18 | КонецФункции"
        tree = "Documents\n├── ЗаказПокупателя.xml\n├── Оплата.xml\n└── Черновик.xml"
        found = "1 matches in 1 files:\n\n  CommonModules/Цены/Ext/Module.bsl (1 matches):\n    L17: Возврат 1;"
        file = "\n".join(f"{n:>2} | {x}" for n, x in enumerate(rows.TEXTS[effects.PRICES].rstrip("\n").split("\n"), 1))
        for tool, args, text in (
            ("read_procedure", {"path": effects.PRICES, "proc_name": "Курс"}, body),
            ("read_file", {"path": effects.PRICES}, file),
            ("tree", {"path": "Documents", "max_depth": 1}, tree),
            ("grep_summary", {"pattern": "Возврат 1", "path": "CommonModules/Цены"}, found),
        ):
            first, *rest = text.split("\n")
            for lines, ok in (
                ([first, *rest], True),
                ([first, *rest[1:]], False),
                ([first, "А = 1;", *rest], False),
                ([first, *(re.sub(r"^ *\d+ \| |^[├└]── |^    L\d+: ", "", x) for x in rest)], False),
            ):
                with self.subTest(tool, lines=len(lines)):
                    a = Answer(tool, args, "cf", json.dumps("\n".join(lines)))
                    self.assertEqual(sweep.look(a, {})[1] == [], ok)

    def test_cut_mark_does_not_excuse_lost_rows(self) -> None:
        got = self.replay(checks.text, {("cf", "safe_grep"): {"results": [], "truncated": True}}, safe_grep={})
        self.assertEqual(got["text.safe.Цены"], "fail")

    def test_other_spelling_gives_the_same_answer(self) -> None:
        for tool, param, other, (_, main) in ALIKE:
            for wrong, want in (({}, "pass"), ({"total": 1}, "fail")):
                reply = lambda args, w=wrong, o={param: other}: {"total": 7, **(w if args == o else {})}  # noqa: E731
                with self.subTest(tool, main=main, wrong=wrong):
                    found = self.replay(whole, {("cf", tool): reply}, **{tool: {param: {}}})
                    self.assertEqual(found[f"alike.{tool}.{param}"], want)

    def test_every_compared_call_has_its_own_name(self) -> None:
        calls = checks.same_calls()
        self.assertEqual(len(calls), len({json.dumps(x, sort_keys=True) for x in calls.values()}))
        self.assertTrue(
            any("include_flow=True" in x for x in calls) and any("include_code_usages=True" in x for x in calls)
        )

    def test_addition_is_not_an_error(self) -> None:
        """Новое поле, раздел или список с равными значениями выпуск не останавливают, а повтор строки - ошибка."""
        method = {
            "name": "Курс",
            "params": ["Валюта"],
            "param_types": ["Строка", "Строка"],
            "module_path": effects.PRICES,
        }
        self.assertEqual(rows.odd([method]), [])
        self.assertEqual(rows.odd([{**method, "param_info": [{"optional": False}] * 2}]), [])
        line = {"file": effects.PRICES, "line": 3, "text": rows.line_of(effects.PRICES, 3)}
        self.assertEqual(rows.odd({"matches": {effects.PRICES: [line]}}), [])
        self.assertTrue(rows.odd({"matches": {effects.PRICES: [line, line]}}))
        for wrong in ([method, method], [{**method, "params": ["Валюта", "Валюта"]}]):
            self.assertTrue(rows.odd(wrong))
        self.assertEqual(rows.odd({"items": [{"name": "а"}], "total": 1, "has_more": False}), [])
        self.assertTrue(rows.odd({"items": [{"name": "а"}], "total": 0, "has_more": False}), "строк больше, чем всего")
        section = {"status": "ok", "summary": {}, "items": []}
        self.assertEqual(list(_profile({"sections": {"structure": section, "templates": {"rows": 0}}})), ["structure"])
        page = [{"file": "а.bsl", "line": n, "caller_name": "Курс"} for n in (1, 2, 3)]
        for tool, key, base in (("find_callers_context", "callers", 2), ("find_unresolved_calls", "issues", 1)):
            skip = next(e for e in checks.EFFECTS if (e.tool, e.param) == (tool, "offset"))
            full = {key: [{**x, "no": i} for i, x in enumerate(page)]}
            for rest, ok in ((page[base:], True), (page[base - 1 :], False)):  # у строки есть её номер на странице
                got = {key: [{**x, "no": i} for i, x in enumerate(rest)]}
                self.assertEqual(bool(skip.test(got, full)), ok, tool)
        mode = next(e for e in checks.EFFECTS if (e.tool, e.param) == ("git_search", "mode"))
        for row, ok in (({"file": "а.bsl", "owner": "main"}, True), ({"file": "а.bsl", "line": 2}, False)):
            self.assertEqual(bool(mode.test({"results": [row]}, None)), ok)
        self.assertEqual(names.value({"name": "Курс", "freshness": "ok"}), {"name": "Курс"}, "есть только с индексом")
        plain_ = {"sections": {"based_on": {"summary": {"n": 1}, "items": []}}}
        marked = {"sections": {"based_on": {"summary": {"n": 1, "partial": False}, "items": []}}}
        self.assertEqual(_part(plain_, "based_on"), _part(marked, "based_on"), "пометка исчезла")
        info = {**INFO, "has_new": False}
        for got, want in ((info, "pass"), ({**info, "has_fts": False}, "fail")):
            self.assertEqual(
                self.replay(whole, {("cf", "get_index_info"): got}, get_index_info={}), {"whole.index": want}
            )
        rights = [*PROFILE["roles"][2]]
        for more, ok in (({"note": 1}, True), ({}, True), (None, False)):
            row = (*rights[0][:4], [{**RIGHTS, **more}] if more is not None else [], rights[0][5])
            got = {**PROFILE, "roles": (*PROFILE["roles"][:2], [row, *rights[1:]])}
            a = Answer("get_object_profile", {"name": ORDER}, "cf", "{}")
            with mock.patch.object(narrow, "_profile", lambda _, got=got: got):
                self.assertEqual(narrow.narrow(a, {}) == [], ok, more)

    def test_enum_values_in_every_card(self) -> None:
        """Значения перечислений, на которые ссылаются реквизиты, сверяются в каждой карточке объекта."""
        card = {"category": "InformationRegisters", "object_name": "ЦеныНоменклатуры"}
        good = [{"name": n, "synonym": s} for n, s in rows.MODEL["Enums", "ВидыЦен"].values]
        for v, ok in (
            ({"EnumRef.ВидыЦен": good}, True),
            ({"cfg:EnumRef.ВидыЦен": [{**x, "note": 1} for x in good]}, True),
            ({"EnumRef.ВидыЦен": good[1:]}, False),
            ({"EnumRef.ВидыЦен": [{**good[0], "synonym": "Чужой"}, *good[1:]]}, False),
            ({}, False),
        ):
            self.assertEqual(rows.odd({**card, "enum_values_for_typed_refs": v}) == [], ok, v)

    def test_new_rows_of_find_attributes(self) -> None:
        """Признаки учёта, графы и измерения последовательности пока не видны. Верная строка о них принимается, другая - нет."""
        dim = {"category": "Sequences", "object_name": "Партии", "ts_name": None, "attr_name": "Склад"}
        dim |= {"attr_synonym": "Склад", "attr_type": ["CatalogRef.Склады"], "attr_kind": "dimension"}
        column = {**dim, "category": "DocumentJournals", "object_name": "ЖурналПродаж", "attr_name": "Сумма"}
        column |= {"attr_synonym": "Сумма", "attr_type": None, "attr_kind": "column"}
        for right in (dim, column, {**column, "attr_kind": "attribute", "attr_type": ["Number"]}):
            for got, ok in (
                ([], True),
                ([right], True),
                ([right, right], False),
                *(
                    ([{**right, **x}], False)
                    for x in (
                        {"attr_name": "НетТакого"},
                        {"attr_type": ["Boolean"]},
                        {"attr_kind": "resource"},
                        {"attr_kind": None},
                        {"object_name": "Оплата"},
                        {"ts_name": "Товары"},
                    )
                ),
            ):
                with self.subTest(got):
                    a = Answer("find_attributes", {"object_name": right["object_name"]}, "cf", json.dumps(got))
                    self.assertEqual(sweep.look(a, {}) == ([], []), ok, sweep.look(a, {}))
            self.assertFalse(rows.unseen({**right, "ts_name": "Товары"}))

    def test_new_rows_of_an_object_card(self) -> None:
        """Признак учёта в attributes или в новом разделе, именем или словарём: в остальной карточке ничего не меняется."""
        flag = {"name": "Количественный", "synonym": "Количественный", "type": ["xs:boolean"]}
        card = {"category": "ChartsOfAccounts", "object_name": "Хозрасчетный", "attributes": [], "dimensions": []}
        for key, value, ok in (
            ("attributes", [flag], True),
            ("accounting_flags", [flag], True),
            ("accounting_flags", ["Количественный", "Суммовой"], True),
            ("attributes", [flag, flag], False),
            ("attributes", [{**flag, "type": ["xs:string"]}], False),
            ("attributes", [{**flag, "name": "НетТакого"}], False),
            ("dimensions", [flag], False),
        ):
            with self.subTest(key, value=value):
                left = rows.familiar({"metadata": {**card, key: value}})["metadata"]
                self.assertEqual({k: x for k, x in left.items() if x} == {k: x for k, x in card.items() if x}, ok)

    def test_new_table_of_the_index(self) -> None:
        """Номера строк базы и время у двух одинаковых индексов разные, и в новых таблицах тоже."""
        with tempfile.TemporaryDirectory() as tmp:
            found = []
            for n, tag in ((1, "экспорт"), (5, "экспорт"), (5, "другое")):
                db = Path(tmp) / f"{n}{tag}.db"
                with contextlib.closing(sqlite3.connect(db)) as c:
                    c.execute("create table modules (id integer, rel_path text, mtime real)")
                    c.execute("create table methods (id integer, module_id integer, name text, line integer)")
                    c.execute("create table method_tags (method_id integer, tag text, finished_at real)")
                    c.execute("create table marks (owner integer references method_tags(id), size integer)")
                    c.execute("insert into modules values (?, 'а.bsl', ?)", (n, n))
                    c.execute("insert into methods values (?, ?, 'Курс', 16)", (n + 1, n))
                    c.execute("insert into method_tags values (?, ?, ?)", (n + 1, tag, n))
                    c.commit()
                found.append(index_checks.dump(db))
        self.assertEqual(found[0]["method_tags"], ['{"method_id": "а.bsl::Курс::16", "tag": "экспорт"}'])
        self.assertEqual(found[0], found[1])
        self.assertNotEqual(found[0], found[2])

    def test_answer_of_another_shape_is_a_failed_check(self) -> None:
        """Поле пропало или сменило вид: не прошла проверка ответа, а не сломался сканер."""
        lab = Lab([])
        lab.calls["x"] = Answer("find_path", {}, "cf", '{"found": true, "path": [{}], "depth": 1}')
        sweep.known_names(lab)
        self.assertEqual(
            {c["id"]: c["status"] for c in lab.checks}, {"names.find_path": "pass", "rows.find_path": "fail"}
        )
        row = {"source_type": "method", "text": "Курс", "detail": {"name": "Курс"}}  # путь пропал
        self.assertTrue(sweep.look(Answer("search", {"query": "Курс"}, "cf", json.dumps([row])), {})[1])

    def test_odd_signature_is_not_skipped(self) -> None:
        """Помощник или параметр из непонятной подписи выпал бы из проверок молча."""
        fine = "find_path(from_name, to_name='', limit=50) -> {found}  # путь"
        self.assertEqual(unread(fine), "")
        self.assertEqual(unread("find_all()"), "")
        for odd in ("find_enum_values(enum_name(str|list)) -> {name}", "find_path: путь", "f(a, -> {}) -> []"):
            with self.subTest(odd):
                self.assertNotEqual(unread(odd), "")
                lab = Lab([])
                stand = mock.Mock()
                stand.server.rpc.return_value, stand.session.start = {}, {"available_functions": [fine, odd]}
                lab.stands["cf"] = stand
                lab.learn()
                self.assertEqual([c["status"] for c in lab.checks], ["fail"])
                self.assertIn(odd, lab.checks[0]["actual"])

    def test_wrong_rows_do_not_hide_behind_right_ones(self) -> None:
        """Верная строка есть, рядом неверная о том же: проверка обязана не пройти, а без неверной - пройти."""
        goods = {"object_name": "Номенклатура", "category": "Catalogs", "synonym": "Номенклатура", "owner": "main"}
        module = {"path": effects.PRICES, "category": "CommonModules", "object_name": "Цены", "form_name": None}
        price = {"file": effects.PRICES, "line": 11}
        fields = [{"name": x[0]} for x in next(o for o in model.OBJECTS if o.name == "Договоры").attrs]
        uses = refs.USED["Constant.ОсновнойСклад"][0]._asdict()
        links = [x._asdict() for x in refs.LINKS["Constant.ОсновнойСклад"]]
        for step, cid, tool, wrap, right, wrong in (
            (
                checks.objects,
                "kind.Catalog.поиск.Номенклатура",
                "search_objects",
                None,
                [goods],
                {**goods, "synonym": "Товар"},
            ),
            (
                checks.objects,
                "kind.Catalog.структура.Договоры",
                "get_object_full_structure",
                "attributes",
                fields,
                {"name": "НетТакого"},
            ),
            (
                checks.modules,
                f"module.{names.path(effects.PRICES)}.поиск",
                "find_module",
                None,
                [module],
                {**module, "object_name": "Чужой"},
            ),
            (
                checks.modules,
                f"definition.{names.path(effects.PRICES)}.Пересчитать",
                "find_definition",
                "definitions",
                [price],
                {**price, "line": 1},
            ),
            (
                checks.references,
                "usage.Constant.ОсновнойСклад",
                "find_code_usages",
                "usages",
                [uses],
                {**uses, "path": effects.CALLS, "line": 2},
            ),
            (
                checks.references,
                "ref.Constant.ОсновнойСклад.лишние",
                "find_references_to_object",
                "references",
                links,
                {**links[0], "path": "Roles/Менеджер.xml"},
            ),
        ):
            for reply_rows, want in ((right, "pass"), ([*right, wrong], "fail"), ([wrong, *right], "fail")):
                value, lab = {wrap: reply_rows} if wrap else reply_rows, Lab([])
                reply = lambda name, args=None, *_, tool=tool, value=value, **__: Answer(  # noqa: E731
                    name, args or {}, "cf", json.dumps(value if name == tool else [])
                )
                with mock.patch.object(lab, "call", reply):
                    step(lab)
                with self.subTest(cid, rows=len(reply_rows), first=reply_rows[0] is wrong):
                    self.assertEqual(next(c["status"] for c in lab.checks if c["id"] == cid), want)

    def test_program_path(self) -> None:
        self.assertTrue(server.program(Path("v"), "python").startswith("v"))


if __name__ == "__main__":
    unittest.main()
