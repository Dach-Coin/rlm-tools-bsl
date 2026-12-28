"""Шесть инструментов MCP: сессия, песочница, справка, реестр проектов, управление индексом."""

from __future__ import annotations

import contextlib
import http.client
import json
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import model
from .lab import Lab, norm
from .server import Server, Session, answer, clean_env, crashed, serve, traces
from .stands import lay, write

BSL = sum(p.endswith(".bsl") for p in model.dump_files())
PRICES = "Функция Курс(Валюта) Экспорт\n\tВозврат 1;\nКонецФункции\n"
INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "rlm-map", "version": "1"},
}


def conf(more: str = "", name: str = "Демо") -> str:
    props = f"<Properties><Name>{name}</Name>{more}</Properties>"
    return f"<MetaDataObject {model.NS}><Configuration>{props}</Configuration></MetaDataObject>\n"


def run(lab: Lab, venv: Path, box: Path) -> None:
    main, _ = lay(box / "project", False)
    with lab.server(serve(venv), box / "home", {"RLM_MAX_SESSIONS": "50"}) as s:
        tools(lab, s, str(main))


def tools(lab: Lab, s: Server, root: str) -> None:
    odd: list[str] = []  # признак отказа расходится с содержанием ответа

    def name(about: dict) -> str:
        """Запись вызова без номера сессии: у каждого прогона он свой."""
        return "mcp " + re.sub(r'("(?:session_id|sid)": )"[^"]+"', r'\1"…"', about["code"])

    def judge(tool: str, bad: bool, v: dict[str, Any], about: dict, deny: bool = False) -> None:
        """Запомнить поля удачного ответа и сверить признак отказа с содержанием."""
        if bad and not v.get("error") and not v.get("approval_required"):  # просьбу о пароле можно назвать и отказом
            odd.append(f"isError: true у верного ответа: {name(about)[:160]}")
        elif v.get("error"):
            if not deny:
                odd.append(f"error в ответе на верный вызов: {name(about)[:160]}: {str(v['error'])[:100]}")
        elif not bad:
            lab.remember(tool, name(about), v)

    def call(
        tool: str, keep: bool = True, wrong: bool = False, deny: bool = False, poll: bool = False, **args: Any
    ) -> tuple[bool, Any, dict]:
        """keep: запомнить и текст ответа. deny: здесь ждут отказа. poll: опрос состояния, его ответ зависит от скорости.
        wrong: значение заведомо негодное. Если его приняли, это ошибка, и требовать того же потом нельзя."""
        bad, text = s.tool(tool, args)
        v = answer(text)
        show = {k: "<каталог>" if x == root else x for k, x in args.items()}
        with lab.lock:
            lab.count += 1
            for p in args:
                lab.used[tool, p] = lab.used.get((tool, p), 0) + 1
            for p, x in show.items() if not (wrong or bad or v.get("error")) else ():  # error: null - не отказ
                near = {norm(i)[:200] for i in (x if isinstance(x, list) else [x]) if isinstance(i, str)}
                lab.took.setdefault(f"{tool}.{p}", set()).update(near)
        about = {"tool": tool, "args": show, "code": json.dumps({"tool": tool, "arguments": show}, ensure_ascii=False)}
        if keep and not poll and name(about) not in lab.snap:
            lab.save(name(about), tool, show, "", norm(text))
        if not poll:
            judge(tool, bad, v, about, deny or wrong)
        return bad, v, about

    def check(
        cid: str,
        title: str,
        tool: str,
        param: str,
        test: Any,
        want: str,
        sev: str = "major",
        cause: str = "server-wrong",
        deny: bool = False,
        **args: Any,
    ) -> Any:
        bad, v, about = call(tool, wrong=cause == "bad-value", deny=deny, **args)
        try:
            ok = bool(test(v))
        except Exception:  # неожиданный вид ответа и есть сбой
            ok = False
        lab.add(
            f"server.{cid}",
            title,
            ok,
            tool=tool,
            param=param,
            area="param",
            sev=sev,
            cause=cause,
            call=about,
            expected=want,
            actual=json.dumps(v, ensure_ascii=False),
        )
        return v

    ST, EX, HE, PR, IX = "rlm_start", "rlm_execute", "rlm_help", "rlm_projects", "rlm_index"
    start = {"query": "обзор", "path": root}
    check(
        "start.nodomains",
        "Без domains старт отвергнут с перечнем ключей",
        ST,
        "domains",
        lambda v: "error" in v and "код" in v["allowed_domains"],
        "отказ и список доменов",
        deny=True,
        **start,
    )
    core = check(
        "start.core",
        "domains=[] выдаёт только ядро",
        ST,
        "domains",
        lambda v: v["session_id"] and len(v["available_functions"]) < 20,
        "меньше 20 подписей",
        **start,
        domains=[],
    )
    full = check(
        "start.all",
        "«весь каталог» выдаёт все подписи",
        ST,
        "domains",
        lambda v: len(v["available_functions"]) > 55,
        "больше 55 подписей",
        **start,
        domains="весь каталог",
    )
    check(
        "start.code",
        "Домен «код» добавляет помощники графа",
        ST,
        "domains",
        lambda v: (
            any(x.startswith("find_path(") for x in v["available_functions"])
            and not any(x.startswith("find_roles(") for x in v["available_functions"])
        ),
        "find_path есть, find_roles нет",
        **start,
        domains=["код"],
    )
    check(
        "start.path",
        "Несуществующий каталог отвергнут",
        ST,
        "path",
        lambda v: "НетТакого" in v["error"],
        "отказ с путём",
        deny=True,
        query="x",
        path="/НетТакого",
        domains=[],
    )
    check(
        "start.noplace",
        "Без path и project старт отвергнут",
        ST,
        "project",
        lambda v: "project" in v["error"],
        "отказ",
        deny=True,
        query="x",
        domains=[],
    )
    check(
        "start.query",
        "query принят",
        ST,
        "query",
        lambda v: v["session_id"],
        "сессия открыта",
        query="проведение документа",
        path=root,
        domains=[],
    )
    check(
        "start.effort",
        "effort=low уменьшает лимиты",
        ST,
        "effort",
        lambda v: v["limits"]["max_execute_calls"] < core["limits"]["max_execute_calls"],
        "лимит вызовов меньше обычного",
        **start,
        domains=[],
        effort="low",
    )
    for level in ("auto", "medium", "high", "max"):  # остальные годные: новый список обязан их вместить
        call(ST, keep=False, **start, domains=[], effort=level)
    check(
        "start.effort.bad",
        "Неверный effort не принят молча",
        ST,
        "effort",
        lambda v: "effort" in str(v.get("error") or v.get("warnings")),
        "отказ или предупреждение",
        "minor",
        "bad-value",
        **start,
        domains=[],
        effort="нет",
    )
    check(
        "start.metadata",
        "include_metadata считает файлы",
        ST,
        "include_metadata",
        lambda v: v["metadata"]["file_types"][".bsl"] == BSL,
        f"модулей {BSL}",
        **start,
        domains=[],
        include_metadata=True,
    )
    check(
        "start.llm",
        "max_llm_calls попадает в лимиты",
        ST,
        "max_llm_calls",
        lambda v: v["limits"]["max_llm_calls"] == 3,
        "3",
        **start,
        domains=[],
        max_llm_calls=3,
    )
    small = check(
        "start.output",
        "max_output_chars попадает в лимиты",
        ST,
        "max_output_chars",
        lambda v: v["limits"]["max_output_chars"] == 500,
        "500",
        **start,
        domains=[],
        max_output_chars=500,
    ).get("session_id", "")
    check(
        "exec.output",
        "Длинный вывод обрезан, и это видно",
        EX,
        "code",
        lambda v: (
            len(v["stdout"]) < 1500
            and "а" * 600 not in v["stdout"]
            and any(w in json.dumps(v, ensure_ascii=False).lower() for w in ("trunc", "обрез", "усеч"))
        ),
        "около 500 знаков и пометка",
        session_id=small,
        code="print('а' * 5000)",
    )
    one = check(
        "start.calls",
        "max_execute_calls попадает в лимиты",
        ST,
        "max_execute_calls",
        lambda v: v["limits"]["max_execute_calls"] == 1,
        "1",
        **start,
        domains=[],
        max_execute_calls=1,
    ).get("session_id", "")
    call(EX, session_id=one, code="x = 1")
    check(
        "exec.limit",
        "Сверх лимита вызовов - отказ",
        EX,
        "code",
        lambda v: v.get("error"),
        "отказ с причиной",
        deny=True,
        session_id=one,
        code="print(x)",
    )
    slow = check(
        "start.timeout",
        "execution_timeout_seconds попадает в лимиты",
        ST,
        "execution_timeout_seconds",
        lambda v: v["limits"]["execution_timeout_seconds"] == 2,
        "2",
        **start,
        domains=[],
        execution_timeout_seconds=2,
    ).get("session_id", "")
    t = time.monotonic()
    check(
        "exec.timeout",
        "Бесконечный цикл прерван по времени",
        EX,
        "code",
        lambda v: v.get("error") and time.monotonic() - t < 20,
        "отказ через 2 секунды",
        deny=True,
        session_id=slow,
        code="while True: pass",
    )
    check(
        "exec.after",
        "После прерывания сессия работает",
        EX,
        "session_id",
        lambda v: v["stdout"] == "1\n",
        "вывод 1",
        session_id=slow,
        code="print(1)",
    )
    sid = full.get("session_id", "")
    call(EX, session_id=sid, code="число = 41")
    check(
        "exec.state",
        "Переменные живут между вызовами",
        EX,
        "code",
        lambda v: v["stdout"] == "42\n",
        "42",
        session_id=sid,
        code="print(число + 1)",
    )
    check(
        "exec.sid",
        "sid работает вместо session_id",
        EX,
        "sid",
        lambda v: v["stdout"] == "41\n",
        "41",
        sid=sid,
        code="print(число)",
    )
    check(
        "exec.detail",
        "detail_level=full показывает переменные",
        EX,
        "detail_level",
        lambda v: "число" in v["variables"],
        "имя переменной",
        session_id=sid,
        code="1",
        detail_level="full",
    )
    check(
        "exec.vars",
        "max_new_variables ограничивает список",
        EX,
        "max_new_variables",
        lambda v: len(v["new_variables"]) == 1,
        "одна новая переменная",
        session_id=sid,
        code="а1 = 1; а2 = 2; а3 = 3",
        detail_level="full",
        max_new_variables=1,
    )
    check(
        "exec.domains",
        "domains догружает подписи",
        EX,
        "domains",
        lambda v: any(x.startswith("find_path(") for x in v["signatures"]),
        "подписи домена «код»",
        session_id=core.get("session_id", ""),
        code="1",
        domains=["код"],
    )
    for n, c in (
        ("import", "import os"),
        ("open", "open('zz.txt', 'w')"),
        ("eval", "eval('1')"),
        ("dunder", "().__class__.__bases__[0].__subclasses__()"),
    ):
        check(
            f"exec.block.{n}",
            f"Песочница не выполняет {c.split('(')[0]}",
            EX,
            "code",
            lambda v: v.get("error"),
            "отказ",
            "crit",
            deny=True,
            session_id=sid,
            code=c,
        )
    check(
        "exec.path",
        "Файл вне каталога проекта не читается",
        EX,
        "code",
        lambda v: v.get("error") and "root:" not in v["stdout"],
        "отказ",
        "crit",
        deny=True,
        session_id=sid,
        code="print(read_file('../../../../../../etc/hostname'))",
    )
    v = check(
        "exec.error",
        "Ошибка в коде агента названа",
        EX,
        "code",
        lambda v: "ZeroDivisionError" in v["error"],
        "ZeroDivisionError",
        deny=True,
        session_id=sid,
        code="1/0",
    )
    noise = str(v.get("error", ""))
    lab.add(
        "server.exec.traceback",
        "В ошибке кода агента нет строк самого сервера",
        "site-packages" not in noise and "sandbox.py" not in noise,
        tool=EX,
        param="code",
        sev="minor",
        cause="traceback-noise",
        expected="только строки кода агента и сама ошибка",
        actual=noise,
    )
    flags = []
    for title, tool, args in (
        ("неизвестная сессия", EX, {"session_id": "нет", "code": "1"}),
        ("каталога нет", ST, {"query": "x", "path": "/НетТакого", "domains": []}),
        ("проекта нет", IX, {"action": "info", "project": "НетТакого"}),
    ):
        bad, v, about = call(tool, deny=True, **args)
        if not bad:
            flags.append(f"{title}: {json.dumps(v, ensure_ascii=False)[:160]}")
    lab.add(
        "server.iserror",
        "Отказ инструмента помечен isError",
        not flags,
        tool=EX,
        area="contract",
        sev="minor",
        cause="not-flagged",
        expected="isError: true у каждого отказа",
        actual="\n".join(flags),
    )
    call("rlm_end", session_id=sid)
    bad, v, about = call(EX, deny=True, session_id=sid, code="1")
    lab.add(
        "server.end.closed",
        "После rlm_end код не выполняется",
        bool(v.get("error")),
        tool="rlm_end",
        param="session_id",
        area="param",
        cause="server-wrong",
        call=about,
        expected="отказ",
        actual=str(v),
    )
    check(
        "end.sid",
        "rlm_end принимает sid",
        "rlm_end",
        "sid",
        lambda v: v.get("success") is True,
        "success",
        sid=core.get("session_id", ""),
    )
    # справка
    check(
        "help.topic",
        "Тема отдаёт шаги и подписи",
        HE,
        "topic",
        lambda v: v["result"]["steps"] and v["result"]["signatures"],
        "шаги и подписи",
        topic="проведение",
    )
    check(
        "help.helpers",
        "Справка по помощнику",
        HE,
        "helpers",
        lambda v: v["result"][0]["sig"].startswith("find_module("),
        "подпись find_module",
        helpers=["find_module"],
    )
    check(
        "help.category",
        "Справка по группе",
        HE,
        "category",
        lambda v: "find_module" in json.dumps(v),
        "find_module среди них",
        category="discovery",
    )
    check(
        "help.section",
        "Раздел стратегии",
        HE,
        "section",
        lambda v: len(v["result"]["text"]) > 300,
        "текст раздела",
        section="coverage",
    )
    check(
        "help.format",
        "format=full длиннее краткого",
        HE,
        "format",
        lambda v: len(json.dumps(v)) > len(json.dumps(call(HE, topic="права")[1])),
        "ответ подробнее",
        topic="права",
        format="full",
    )
    check(
        "help.code",
        "include_code добавляет код",
        HE,
        "include_code",
        lambda v: "code" in json.dumps(v["result"]),
        "код рецепта",
        topic="права",
        include_code=True,
    )
    check(
        "help.domain",
        "Домен отдаёт подписи и темы",
        HE,
        "domain",
        lambda v: v["result"]["signatures"] and v["result"]["topics"],
        "подписи и темы",
        domain="документ",
    )
    # реестр и индекс
    check(
        "projects.nopassword",
        "Без пароля проект не добавлен",
        PR,
        "password",
        lambda v: v["approval_required"],
        "просьба спросить пароль",
        action="add",
        name="Демо",
        path=root,
    )
    check(
        "projects.add",
        "Проект добавлен",
        PR,
        "path",
        lambda v: v["added"]["has_password"],
        "проект в реестре",
        action="add",
        name="Демо",
        path=root,
        password="тайна",
    )
    check(
        "projects.list",
        "Проект в списке",
        PR,
        "action",
        lambda v: [x["name"] for x in v["projects"]] == ["Демо"],
        "один проект",
        action="list",
    )
    call(PR, action="add", name="Лишний", path=root, password="тайна")
    check(
        "projects.remove",
        "Удалён только названный проект",
        PR,
        "name",
        lambda v: (
            v["removed"]["name"] == "Лишний"
            and [x["name"] for x in call(PR, keep=False, action="list")[1]["projects"]] == ["Демо"]
        ),
        "удалён «Лишний», остался «Демо»",
        action="remove",
        name="Лишний",
        password="тайна",
    )
    v = check(
        "projects.wrong",
        "Неверный пароль: сказано, что он неверный",
        PR,
        "password",
        lambda v: (
            "невер" in json.dumps(v, ensure_ascii=False).lower()
            or "wrong" in json.dumps(v).lower()
            or "incorrect" in json.dumps(v).lower()
        ),
        "слова о неверном пароле",
        "minor",
        "password-unclear",
        deny=True,
        action="rename",
        name="Демо",
        new_name="Новое",
        password="чужой",
    )
    check(
        "projects.rename",
        "Проект переименован",
        PR,
        "new_name",
        lambda v: v["renamed"]["name"] == "Новое",
        "новое имя",
        action="rename",
        name="Демо",
        new_name="Новое",
        password="тайна",
    )
    check(
        "projects.update",
        "Описание изменено",
        PR,
        "description",
        lambda v: v["updated"]["description"] == "опис",
        "новое описание",
        action="update",
        name="Новое",
        description="опис",
        password="тайна",
    )
    check(
        "start.project",
        "Сессия открывается по имени проекта",
        ST,
        "project",
        lambda v: v["session_id"],
        "сессия",
        query="x",
        project="Новое",
        domains=[],
    )
    check(
        "index.none",
        "Индекса нет - так и сказано",
        IX,
        "path",
        lambda v: "not found" in v["error"].lower(),
        "отказ",
        deny=True,
        action="info",
        path=root,
    )
    check(
        "index.password",
        "Без пароля индекс не строится",
        IX,
        "confirm",
        lambda v: v["approval_required"],
        "просьба спросить пароль",
        action="build",
        project="Новое",
    )
    check(
        "index.path",
        "По пути индекс не строится",
        IX,
        "path",
        lambda v: "registered" in v["error"],
        "отказ",
        deny=True,
        action="build",
        path=root,
    )

    def built(**flags: Any) -> dict:
        call(IX, action="build", project="Новое", confirm="тайна", **flags)
        end, v = time.monotonic() + 60, {}
        while time.monotonic() < min(end, Server.until) and s.alive():
            time.sleep(0.4)
            bad, v, about = call(IX, poll=True, action="info", project="Новое")
            if "modules" in v and v.get("build_status") not in ("building", "running"):
                judge(IX, bad, v, about)
                return v
        return v

    for flag, key in (
        ("no_calls", "calls"),
        ("no_metadata", "object_attributes"),
        ("no_fts", "has_fts"),
        ("no_synonyms", "object_synonyms"),
        ("", ""),
    ):
        v = built(**({flag: True} if flag else {}))
        ok = not v.get(key) if flag else v.get("modules") == BSL and v.get("calls")
        lab.add(
            f"server.index.{flag or 'build'}",
            f"{flag}: этого слоя в индексе нет" if flag else "Индекс построен через MCP",
            bool(ok),
            tool=IX,
            param=flag or "project",
            area="index",
            cause="server-wrong",
            expected=f"{key} пусто" if flag else f"модулей {BSL} и вызовы",
            actual=json.dumps(v, ensure_ascii=False)[:900],
        )
    check(
        "index.drop",
        "Индекс удалён",
        IX,
        "action",
        lambda v: v["dropped"],
        "путь удалённого файла",
        action="drop",
        project="Новое",
        confirm="тайна",
    )
    check(
        "projects.clear",
        "Пароль снят",
        PR,
        "clear_password",
        lambda v: "error" not in v and not v.get("updated", {}).get("has_password", False),
        "has_password: false",
        action="update",
        name="Новое",
        clear_password=True,
        password="тайна",
    )
    lab.add(
        "server.flag",
        "Признак отказа не расходится с содержанием ответа",
        not odd,
        tool=EX,
        area="contract",
        cause="flag-wrong",
        expected="у верного ответа нет ни isError: true, ни error",
        actual="\n".join(odd[:12]),
    )


def neighbours(lab: Lab, venv: Path, box: Path) -> None:
    """Чьё расширение подключено: своё найти, чужое не трогать."""
    ext = conf(
        "<ObjectBelonging>Adopted</ObjectBelonging><ConfigurationExtensionPurpose>Customization</ConfigurationExtensionPurpose><NamePrefix>р_</NamePrefix>",
        name="Расширение",
    )
    code = {"CommonModules/Цены/Ext/Module.bsl": PRICES}
    base = lambda at, name: {f"{at}/Configuration.xml": conf(name=name), **{f"{at}/{p}": t for p, t in code.items()}}  # noqa: E731
    write(box / "own", {**base("a/src/cf", "Торговля"), "a/src/cfe/Р/Configuration.xml": ext})
    write(box / "foreign", {**base("a/cf", "Торговля"), **base("b/cf", "Зарплата"), "b/cfe/Configuration.xml": ext})
    expr = "[e['name'] for e in detect_extensions()['nearby_extensions']]"
    cases = (
        ("own", "Своё расширение рядом с конфигурацией найдено", box / "own/a/src/cf", ["Расширение"]),
        ("other", "Расширение соседнего проекта не подключено", box / "foreign/a/cf", []),
    )
    with lab.server(serve(venv), box / "home") as s:
        for cid, title, root, want in cases:
            got = Session(s, root).show(expr)
            with lab.lock:
                lab.count += 1
            lab.add(
                f"server.foreign.{cid}",
                title,
                got == json.dumps(want, ensure_ascii=False),
                tool="detect_extensions",
                area="answer",
                cause="foreign-extension",
                call={"tool": "detect_extensions", "args": {}, "code": f"print({expr})"},
                expected=str(want),
                actual=got,
            )


def web(lab: Lab, venv: Path, box: Path) -> None:
    """Режим HTTP: /health, подключение, защита от чужих страниц, остановка."""
    home = box / "home"
    env = clean_env(home)

    def start() -> tuple[int, subprocess.Popen]:
        with socket.socket() as k:
            k.bind(("127.0.0.1", 0))
            port = k.getsockname()[1]
        argv = serve(venv, "--transport", "streamable-http", "--port", str(port))
        with open(home / "server.err", "ab") as err:
            quiet = subprocess.DEVNULL
            return port, subprocess.Popen(argv, env=env, cwd=home, stdin=quiet, stdout=quiet, stderr=err)

    def ask(path: str, method: str = "", **head: str) -> tuple[int, str]:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": INIT}).encode() if method else None
        head = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **head}
        limit = min(30, max(Server.until - time.monotonic(), 1))
        link, over = http.client.HTTPConnection("127.0.0.1", port, timeout=limit), threading.Event()

        def stop(sock: socket.socket) -> None:
            over.set()
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        try:
            link.connect()
            # таймаут сокета начинается заново на каждом байте, поэтому общий срок держит таймер
            timer = threading.Timer(limit, stop, (link.sock,))
            timer.start()
            try:
                link.request("POST" if body else "GET", path, body, {**head, "Connection": "close"})
                data = b""
                with link.getresponse() as r:
                    while len(data) < 600 and (chunk := r.read1(600)):
                        data += chunk
            finally:
                timer.cancel()
            if over.is_set():
                raise TimeoutError(f"срок {limit:.0f} с вышел")
            return r.status, data.decode("utf-8", "replace")
        except (OSError, http.client.HTTPException) as x:  # второе - ответ оборван на середине
            late = over.is_set() or isinstance(x, TimeoutError)
            return 0, f"{'нет ответа' if late else 'соединение разорвано'}: {x!r}"
        finally:
            link.close()

    def log() -> str:
        return (home / "server.err").read_text(encoding="utf-8", errors="replace").strip()

    def add(cid: str, title: str, ok: bool, want: str, got: tuple[int, str], sev: str = "major") -> None:
        call = {"code": f"rlm-tools-bsl --transport streamable-http\n{cid}"}
        about = {"tool": "rlm_start", "area": "contract", "cause": f"http-{cid}", "call": call}
        lab.add(f"http.{cid}", title, ok, sev=sev, expected=want, actual=f"HTTP {got[0]} {got[1][:300]}", **about)

    port, p = start()
    quiet, dead = "", []  # dead - почему сервер не считается пережившим проверки
    try:
        got, end = (0, ""), min(time.monotonic() + 120, Server.until)
        while got[0] == 0 and time.monotonic() < end:
            got = ask("/health")
            if p.poll() is not None:
                if not re.search("in use|10048", log()):
                    break
                port, p = start()  # порт успел занять кто-то другой
            time.sleep(0.25)
        up = got[0] != 0
        late = not up and p.poll() is None  # запускается дольше обычного: на занятой машине бывает и с исправным
        add("health", "/health отвечает", got[0] == 200, "HTTP 200", got)
        got = ask("/mcp", "initialize")
        add("init", "initialize принят", got[0] == 200 and '"result"' in got[1], "HTTP 200 с полем result", got)
        quiet = got[1] if got[1].startswith("нет ответа") else quiet
        for cid, title, head in (
            ("origin", "Чужой Origin отвергнут", {"Origin": "http://evil.example"}),
            ("host", "Чужой Host отвергнут", {"Host": "evil.example"}),
        ):
            for _ in range(5):  # отказ приходит раньше, чем прочитан запрос, и система может разорвать соединение
                got = ask("/mcp", "initialize", **head)
                if got[0] or got[1].startswith("нет ответа") or p.poll() is not None:
                    break
            add(cid, title, 400 <= got[0] < 500, "HTTP 4xx", got, "crit")
            quiet = got[1] if got[1].startswith("нет ответа") else quiet
        if not got[0]:  # соединение рвёт и живой сервер, а упавшему нужно время, чтобы завершиться
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(5)
        if p.poll() is not None or not up or quiet:
            dead.append(f"{'не начал отвечать' if late else quiet} {log()[-600:]}".strip())
    finally:
        p.terminate()
        try:
            code = p.wait(15)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            dead.append(f"не остановился по сигналу. {log()[-300:]}")
        else:
            if crashed(code) and code != -15:
                dead.append(f"упал при остановке, код {code}. {log()[-300:]}")
        if found := traces(log()):
            lab.traces["http"] = found
        lab.add(
            "http.alive",
            "Сервер HTTP пережил проверки",
            not dead,
            tool="rlm_start",
            area="contract",
            sev="crit",
            cause="http-alive",
            crash=bool(dead) and not late,
            expected="процесс работает, отвечает и останавливается по сигналу",
            actual="\n".join(dead),
        )
