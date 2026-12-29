import os
import sys
import tempfile
from pathlib import Path

# Ensure tests/ is on sys.path so bare imports work on all platforms
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest
from types import SimpleNamespace

from test_bsl_helpers import _make_bsl_fixture


def pytest_configure(config):
    # Register custom marker so `pytest --strict-markers` does not warn.
    config.addinivalue_line(
        "markers",
        "strategy_mode_slim: run test under RLM_STRATEGY_MODE=slim (default in tests is 'full' for back-compat)",
    )


@pytest.fixture(autouse=True)
def _strategy_mode_default(request, monkeypatch):
    """Pin RLM_STRATEGY_MODE for every test based on marker presence.

    Default in tests is ``full`` so existing assertions ("== HELPERS ==",
    "Step 0 — UNDERSTAND", etc.) keep matching. Tests that need slim opt-in
    via ``@pytest.mark.strategy_mode_slim``.

    The fixture sets the env explicitly in BOTH directions — without this,
    a stray ``RLM_STRATEGY_MODE=slim`` in the developer's shell would silently
    flip every legacy assertion to slim and hide regressions.
    """
    mode = "slim" if "strategy_mode_slim" in request.keywords else "full"
    monkeypatch.setenv("RLM_STRATEGY_MODE", mode)


@pytest.fixture(scope="session", autouse=True)
def _prewarm_off_by_default():
    """Фоновый прогрев живого каталога выключен для ВСЕЙ сюиты (v1.36.0).

    Он не влияет ни на состав каталога, ни на его порядок (та же функция под тем
    же замком), поэтому его отсутствие ничего не маскирует. Зато включённым он
    запускал бы ``os.scandir`` по tmp-дереву на КАЖДУЮ session/backend-конструкцию,
    а на Windows открытый handle каталога ломает уборку ``TemporaryDirectory``.

    Scope именно SESSION, а не function: в ``tests/test_sandbox_process.py``
    фикстура ``backend(scope="module")`` конструирует ``ProcessSandboxBackend`` и
    запускает worker ДО setup function-scoped autouse — прогрев успел бы
    стартовать. Session-фикстура не может зависеть от function-scoped
    ``monkeypatch``, поэтому она точечно сохраняет и восстанавливает один ключ.

    ИСКЛЮЧЕНИЕ — ``TestLiveCatalogPrewarm``: у него СВОЯ class-autouse фикстура
    ``_prewarm_on``, которая возвращает прогрев. Полагаться на то, что каждый
    тест класса вспомнит включить его сам, нельзя: часть тестов проходила бы
    вхолостую, а тест с барьером падал бы по таймауту.
    """
    key = "RLM_PREWARM_LIVE_CATALOG"
    previous = os.environ.get(key)
    os.environ[key] = "0"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


@pytest.fixture(autouse=True)
def _sandbox_mode_default(monkeypatch):
    """Pin RLM_SANDBOX_MODE=inline для существующей suite (§16.3 плана v1.29.0).

    Многие тесты monkeypatch-ят объекты процесса, которые spawn-child не увидит.
    Process-mode integration-тесты ставят RLM_SANDBOX_MODE=process локальным
    monkeypatch.setenv ПОВЕРХ этой autouse-фикстуры.
    """
    monkeypatch.setenv("RLM_SANDBOX_MODE", "inline")


@pytest.fixture(autouse=True)
def _isolate_ext_display_env(monkeypatch):
    """Снять переменные, управляющие агент-facing представлением расширений.

    Существующие тесты ассертят ПОЛНЫЕ списки расширений (напр.
    ``test_strategy_ext_budget.py`` ждёт все 14 ``Расш0..Расш13``). Стрэй
    ``RLM_EXT_LIST_CAP`` в шелле разработчика/CI урезал бы их и уронил тест на
    нерелевантной причине. Снимаем обе переменные перед каждым тестом по образцу
    ``_strategy_mode_default``; тесты, которым нужно конкретное значение,
    ставят его локальным ``monkeypatch.setenv`` поверх этой autouse-фикстуры.
    """
    monkeypatch.delenv("RLM_EXT_LIST_CAP", raising=False)
    monkeypatch.delenv("RLM_EXT_OVERRIDE_DETAIL", raising=False)


@pytest.fixture(autouse=True)
def _isolate_catalog_mode_env(monkeypatch):
    """Снять ``RLM_CATALOG_MODE`` перед каждым тестом (v1.41.0).

    ``all``, унаследованный из окружения разработчика или CI, молча поменял бы смысл
    всех slim-тестов: весь каталог вместо ядра и доменов, без блока доменов. Тесты
    режима ``all`` ставят переменную локальным ``monkeypatch.setenv`` поверх этой
    autouse-фикстуры — по образцу ``_isolate_ext_display_env``.
    """
    monkeypatch.delenv("RLM_CATALOG_MODE", raising=False)


@pytest.fixture(scope="session", autouse=True)
def _tmp_dirs_without_neighbours(tmp_path_factory):
    """Временный каталог теста лежит в собственном родителе, а не рядом с каталогами прошлых тестов.

    ``detect_extension_context`` при сборке индекса и на ``rlm_start`` осматривает соседей проекта на два
    уровня вверх. У ``tmp_path`` соседи — каталоги ВСЕХ прошлых тестов, поэтому каждая сборка обходила их
    заново и суита замедлялась по ходу прогона квадратично. Заодно чужие фикстуры-расширения попадали в ответ,
    и результат зависел от порядка тестов.

    Уровней два, потому что и обход идёт на два уровня. Тест, которому соседи нужны, создаёт их внутри
    своего каталога.

    ``tempfile`` переводится туда же: в общем временном каталоге соседи — сам ``pytest-of-<user>`` со всеми
    тестами и чужие файлы машины, и случайная выгрузка 1С рядом роняла тесты, которые ждут пустого окружения.
    """
    original = tmp_path_factory.mktemp

    def mktemp(basename, numbered=True):
        path = original(basename, numbered=numbered) / "p" / "t"
        path.mkdir(parents=True)
        return path

    previous_tempdir = tempfile.tempdir
    tmp_path_factory.mktemp = mktemp
    tempfile.tempdir = str(mktemp("tempfile"))
    try:
        yield
    finally:
        tempfile.tempdir = previous_tempdir
        tmp_path_factory.mktemp = original


@pytest.fixture(autouse=True)
def _isolate_real_home(_home_dirs, monkeypatch):
    """Default-isolation: every test writes indexes AND file-cache to tmp dirs.

    Without this:
    - ``IndexBuilder.build()`` without a test-local ``RLM_INDEX_DIR`` patch
      writes a ~360 KiB ``bsl_index.db`` into the developer's real
      ``~/.cache/rlm-tools-bsl/<hash>/``.
    - ``rlm_start`` / cache helpers without a test-local ``RLM_CONFIG_FILE``
      patch resolve ``cache._cache_base()`` to ``Path.home()/.cache/...`` and
      drop ``file_index.json`` files there.

    Found in v1.9.2 smoke test: a single ``pytest -q`` run accumulated 19
    stale ``bsl_index.db`` and 87 stale ``file_index.json`` in real home.

    Three-layer isolation:
    1. Set ``RLM_INDEX_DIR`` → indexes go to a session-shared tmp dir.
    2. Set ``RLM_CONFIG_FILE`` → ``_cache_base()`` resolves to
       ``dirname/cache`` WITHOUT touching ``Path.home()``. Layers 1 and 2 are
       env vars, so they are the only ones that survive ``spawn``: v1.29.0
       process-mode workers are separate processes and do NOT inherit the
       ``Path.home`` patch below. Without this layer every no-index process
       test wrote ``file_index.json`` into the developer's real ``~/.cache``.
    3. Patch ``pathlib.Path.home`` → in-process code that still falls back to
       ``Path.home()/.cache/...`` (migration helper) sees a fake home.

    Tests that explicitly verify fallback behavior (migration tests, cache
    tests) can still override any layer — monkeypatch applies later
    changes on top of this autouse setup.
    """
    import pathlib

    case_dir = next(_home_dirs)
    isolated_root = case_dir / "index"
    fake_home = case_dir / "home"
    isolated_root.mkdir(parents=True)
    fake_home.mkdir()
    monkeypatch.setenv("RLM_INDEX_DIR", str(isolated_root))
    # Файл намеренно не создаётся: нужен только его dirname. load_config()
    # на отсутствующем пути — no-op.
    monkeypatch.setenv("RLM_CONFIG_FILE", str(fake_home / "service.json"))
    monkeypatch.setattr(pathlib.Path, "home", lambda: fake_home)


@pytest.fixture(scope="session")
def _home_dirs(tmp_path_factory):
    """Каталоги для ``_isolate_real_home``: один общий корень и свой счётчик.

    ``mktemp`` подбирает номер перечислением всего временного каталога сессии. Два вызова на каждый тест
    перечитывали его заново, а сами добавляли по каталогу и ссылке ``*current``: цена росла квадратично.
    """
    import itertools

    root = tmp_path_factory.mktemp("rlm_home")
    return (root / str(n) for n in itertools.count())


@pytest.fixture(autouse=True)
def _isolate_llm_env(monkeypatch):
    """Снять LLM-переменные окружения перед каждым тестом (§18.10.1 плана v1.29.0).

    Критично именно для process mode: worker пробует провайдера по env, а env
    наследуется spawn-ребёнком. Без снятия ``has_llm_tools`` зависел бы от
    того, экспортирован ли ключ в шелле разработчика, и parity-тесты падали бы
    по причине, не связанной с паритетом. Тесты, которым нужен провайдер,
    ставят переменные локальным ``monkeypatch.setenv`` поверх этой фикстуры.
    """
    for var in ("ANTHROPIC_API_KEY", "RLM_LLM_BASE_URL", "RLM_LLM_MODEL", "RLM_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def bsl_env(tmp_path):
    """Shared BSL test environment with default CF fixture.

    Returns SimpleNamespace with:
        path  – tmp_path (pathlib.Path) where the CF structure lives
        bsl   – dict of BSL helper functions
        helpers – dict of generic helper functions
    """
    tmpdir = str(tmp_path)
    bsl, helpers = _make_bsl_fixture(tmpdir)
    return SimpleNamespace(path=tmp_path, bsl=bsl, helpers=helpers)
