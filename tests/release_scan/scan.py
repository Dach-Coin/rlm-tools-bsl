#!/usr/bin/env python3
"""Карта rlm-tools-bsl: что отвалилось в помощниках, параметрах, ответах и индексе.

  python scan.py                                   последний выпуск против предыдущего
  python scan.py --release 1.53.0 --baseline 1.52.0
  python scan.py --source .                        своя сборка из каталога исходников

Код возврата: 0 - ничего не отвалилось, 1 - отвалилось, 2 - сервер упал,
3 - ничего не отвалилось, но проверено не всё (прошлый выпуск не скачался, его отчёт неполный или самопроверка
сканера не прошла), 4 - сбой сканера. Код 3 выпуск не останавливает, а даёт предупреждение.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import signal
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if sys.version_info < (3, 10):
    sys.exit("Нужен Python 3.10 или новее: столько же требует сам rlm-tools-bsl.")

from rlmmap import checks, index_checks, release, report, selftest, server_checks, stands, static_py
from rlmmap.lab import Lab
from rlmmap.server import Server, remove

HERE = Path(__file__).resolve().parent
# Секунд на прогон. Задача в GitHub Actions живёт 60 минут, а прогонов до трёх.
LIMIT = 900 if os.environ.get("GITHUB_ACTIONS") else 1800


def known() -> list[dict]:
    return json.loads((HERE / "known_issues.json").read_text(encoding="utf-8"))


def accepted() -> list[dict]:
    """Намеренные изменения. Запись действует, пока сравниваем с версией baseline, потом её можно удалить."""
    out = json.loads((HERE / "accepted_changes.json").read_text(encoding="utf-8"))
    for n, e in enumerate(out, 1):
        if not all(isinstance(e.get(k), str) and e[k].strip() for k in ("id", "baseline", "reason")):
            raise SystemExit(f"accepted_changes.json, запись {n}: нужны id, baseline и reason")
    return out


def scan(venv: Path, source: Path | None, version: str, keep: bool) -> dict:
    started = time.monotonic()
    Server.until = started + LIMIT
    box = Path(tempfile.mkdtemp(prefix="rlm-map-")).resolve() / "x"
    line = f"rlm-tools-bsl {release.version_of(venv)}, Python {platform.python_version()}"
    print(f"Проверяю {line}", flush=True)
    lab, static = Lab(known()), {"tools": {}}

    def done() -> dict:
        return report.build(lab, static, version, line, platform.python_version(), time.monotonic() - started)

    def ready(ok: bool, actual: str = "") -> None:
        kw = {"tool": "rlm_start", "area": "tool", "sev": "crit", "cause": "server-down"}
        lab.add(
            "server.start", "Сервер запускается", ok, expected="сервер отвечает, сессия открыта", actual=actual, **kw
        )

    try:
        try:
            stands.build(lab, venv, box / "s")
            lab.learn()
        except Exception as exc:  # не запустился или прислал ответ не той формы
            ready(False, f"{type(exc).__name__}: {exc}")
            return done()
        ready(bool(lab.schema), "нет ни одного инструмента")
        if not lab.schema:
            return done()
        with ThreadPoolExecutor(4) as pool:
            jobs = [
                pool.submit(checks.guard, lab, index_checks.run, venv, box / "i"),
                pool.submit(checks.guard, lab, server_checks.run, venv, box / "m"),
                pool.submit(checks.guard, lab, server_checks.neighbours, venv, box / "n"),
                pool.submit(checks.guard, lab, server_checks.web, venv, box / "w"),
            ]
            for step in checks.STEPS:
                checks.guard(lab, step)
            for j in jobs:
                j.result()
        checks.guard(lab, selftest.effects, area="source")
        checks.guard(lab, selftest.damage, venv, box / "s", area="source")
        checks.guard(lab, checks.crashes)
        checks.uncovered(lab)
        if source:
            checks.guard(lab, lambda _: static.update(static_py.run(source, lab.schema)), area="source")
        lab.close()
        checks.guard(lab, checks.protocol)
        return done()
    finally:
        lab.close()
        if keep:
            print(f"Временная папка сохранена: {box}")
        else:
            remove(box.parent)


def by_version(version: str, args: argparse.Namespace) -> dict:
    """Отчёт версии: готовый из results или новый прогон."""
    path = args.out / version / "report.json"
    if path.is_file() and not args.fresh:
        try:
            rep = report.read(path)
            if not report.cut(rep):  # оборванный отчёт не годится: сравнивать пришлось бы с пустотой
                return rep
        except release.Unavailable as exc:  # недописан: прогон прервали
            print(f"{exc} Проверяю версию {version} заново.")
    venv, source = release.get(version, args.cache), release.source(version, args.cache)
    started = time.monotonic()
    rep = scan(venv, source, version, args.keep)
    if (
        report.cut(rep) and time.monotonic() - started < LIMIT / 4
    ):  # сбой бывает разовым; зависшую версию второй раз не ждём
        rep = scan(venv, source, version, args.keep)
    save(rep, None, args.out / version)
    return rep


def save(rep: dict, diff: dict | None, folder: Path) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.json").write_text(json.dumps(rep, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (folder / "summary.txt").write_text(report.summary(rep, diff) + "\n", encoding="utf-8")
    report.html(rep, diff, folder / "map.html")
    return report.drafts(rep, diff, folder / "new_issues")


def stops(rep: dict, base: dict | None, diff: dict | None, accept: list[dict]) -> tuple[list[str], dict[str, str]]:
    """Из-за чего выпуск нельзя публиковать: (сервер упал, {id: что не так}). Итог остаётся в rep["verdict"].

    Проверки из report.QUIET не в счёт: они зависят от текста исходников, а не от ответов."""
    was = {c["id"]: c["status"] for c in base["checks"]} if base else {}
    by = {c["id"]: c for c in rep["checks"]}
    down = [
        i for i in report.SERVER if by.get(i, {}).get("status") == "fail"
    ]  # и если прошлая версия упала так же: проверить сборку не вышло
    found = [
        (c["id"], f"проверка сломалась на ответе, {c['actual']}")
        for c in rep["checks"]
        if base  # не с чем сравнить: сломаться она могла и раньше
        if c["cause"] == "scanner-crash"
        and c["status"] == "fail"
        and c["area"] not in report.QUIET
        and c["id"] not in was
    ]
    if diff and "server.start" not in down:  # не запустился: остальное только следствие
        found += [
            (i, "работало и перестало")
            for i in diff["regressed"]
            if by[i]["area"] not in report.QUIET and i not in down
        ]
        found += [(s["id"], s["what"]) for s in diff["schema"] if s["bad"]]
        found += [(f["id"], "больше нет или пусто во всех ответах") for f in diff["fields"]]
        if not down:  # после падения не выполнилось почти всё, причина уже названа
            found += [(c["id"], "проверка раньше проходила, а теперь не выполнилась") for c in diff["vanished"]]
            found += [(c["id"], f"раньше отвечал, а теперь {c['what']}") for c in diff["refused"]]
    why: dict[str, str] = {}
    for i, text in found:
        why[i] = f"{why[i]}; {text}" if i in why else text
    old = diff["old"].removesuffix("-local") if diff else None
    fine = {e["id"]: e["reason"] for e in accept if e["baseline"] == old and e["id"] in why}
    why = {i: text for i, text in why.items() if i not in fine}
    rep["verdict"] = {"down": down, "stops": why, "accepted": fine}
    return down, why


def previous(args: argparse.Namespace, number: str) -> dict:
    """Отчёт версии, с которой сравниваем."""
    if args.baseline and args.baseline.endswith(".json"):
        return report.read(Path(args.baseline))
    prev = (args.baseline or "").lstrip("v") or release.published(
        number or None, same=bool(args.source and not args.publish)
    )
    return by_version(prev, args)


def cancelled(*_: object) -> None:
    Server.cancel()
    sys.exit(143)


def main() -> int:
    signal.signal(signal.SIGTERM, cancelled)
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--release", metavar="X.Y.Z", help="выпуск с PyPI; по умолчанию последний")
    ap.add_argument("--source", type=Path, help="проверить свою сборку: корень репозитория с файлом pyproject.toml")
    ap.add_argument(
        "--baseline",
        metavar="X.Y.Z|report.json|no",
        help="с чем сравнить; по умолчанию предыдущий выпуск, no - не сравнивать",
    )
    ap.add_argument(
        "--publish", action="store_true", help="сборка готовится к выпуску: сравнить с меньшим номером версии"
    )
    ap.add_argument("--out", type=Path, default=HERE / "results", help="папка отчётов")
    ap.add_argument("--cache", type=Path, default=HERE / "cache", help="папка окружений и скачанных исходников")
    ap.add_argument("--fresh", action="store_true", help="прогнать прошлую версию заново, даже если её отчёт уже есть")
    ap.add_argument("--keep", action="store_true", help="не удалять временную папку")
    args = ap.parse_args()
    args.out, args.cache = args.out.resolve(), args.cache.resolve()
    accept = accepted()
    if args.baseline and args.baseline.endswith(".json") and not Path(args.baseline).is_file():
        ap.error(f"нет файла {args.baseline}")

    args.cache.mkdir(parents=True, exist_ok=True)
    if args.source:
        source = args.source.resolve()
        if not (source / "pyproject.toml").is_file():
            ap.error(f"в {source} нет файла pyproject.toml")
        shutil.rmtree(args.cache / "venv-local", ignore_errors=True)
        venv = release.install(str(source), args.cache / "venv-local")
        number = release.version_of(venv)
        version = (number or "0.0.0") + "-local"
    else:
        number = version = args.release.lstrip("v") if args.release else release.published()
        venv, source = release.get(version, args.cache), release.source(version, args.cache)

    rep = scan(venv, source, version, args.keep)  # раньше прошлой версии: упавшую сборку видно и без сравнения
    base, gaps = None, []
    if args.baseline != "no":
        try:
            base = previous(args, number)
        except release.Unavailable as exc:
            failed = sum(c["status"] == "fail" for c in rep["checks"])
            gaps.append(
                f"Сравнить не с чем, новые сбои не отличить от прежних. Всего не прошло проверок: {failed}. {exc}"
            )
    diff = report.compare(rep, base) if base else None
    down, broken = stops(rep, base, diff, accept)
    if down or broken or report.cut(rep):
        lost = f"Не прошло то, что проходило раньше: {len(down) + len(broken)}."
        why = lost if down or broken else f"Прогон неполный: {'; '.join(report.cut(rep))}."
        print(f"{why} Проверяю ещё раз, чтобы отсеять случайность.", flush=True)
        again = scan(venv, source, version, args.keep)
        down_again = stops(again, base, None, accept)[0]
        if down and not down_again:
            rep, again = again, rep  # показываем прогон, который дошёл до конца
        if down or down_again:
            report.crashed(rep, again)  # по оборванному прогону остальное не перепроверить
        else:
            report.confirm(rep, again, base)
        diff = report.compare(rep, base) if base else None
        down, broken = stops(rep, base, diff, accept)
    gaps += [
        ("Не прошла самопроверка сканера: " if report.blind(c) else "") + f"{c['title']}. {c['actual']}"
        for c in rep["checks"]
        if c["cause"] in ("scanner", "scanner-crash") and c["status"] == "fail"
    ]
    if base and report.cut(base):
        gaps.append(
            f"Отчёт прошлой версии {base['version']} неполный, сравнению с ним верить нельзя. Не прошло: {'; '.join(report.cut(base))}"
        )
    if base and not down and not broken and (same := report.blocked(rep)):  # новый сбой остановил бы выпуск сам
        gaps.append(f"Не прошло и в прошлой версии, поэтому часть проверок ничего не значит: {'; '.join(same)}")
    rep["verdict"]["gaps"] = gaps
    new = save(rep, diff, args.out / version)
    print()
    print(report.summary(rep, diff))
    print(f"\nКарта: {args.out / version / 'map.html'}")
    if new:
        print(f"Черновики issue по новым причинам ({len(new)}): {args.out / version / 'new_issues'}")
    return 2 if down else 1 if broken else 3 if gaps else 0


if __name__ == "__main__":
    try:
        code = main()
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
        elif exc.code != 2:  # с кодом 2 argparse выходит при ошибке в ключах, а здесь 2 - упавший сервер
            raise
        code = 4
    except release.Unavailable as exc:  # не скачалась сама проверяемая версия
        print(exc, file=sys.stderr)
        code = 4
    except Exception:  # код 1 значит «отвалилось», сбой сканера с ним путать нельзя
        traceback.print_exc()
        code = 4
    sys.exit(code)
