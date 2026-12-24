"""Пул параллельных подпроцессов: слоты + очередь, без единого `ui.*`.

Модуль сознательно не знает про nicegui-виджеты (кроме дефолтного спавнера
`background_tasks.create`) — вся логика тестируется без запущенного приложения.

Правила, за которые здесь платили кровью:
- `_run_lifecycle` и `_pump_output` НЕ вызывают `ui.*` (в т.ч. `ui.notify`):
  у background-таски пустой slot-stack, любой `ui.*` падает RuntimeError.
- `_run_lifecycle` cancel-safe: при остановке сервиса NiceGUI отменяет все
  background-таски (бюджет 2 c), и без `terminate()` в `finally` подпроцесс
  осиротеет и продолжит жить/писать в лог/держать порт.
- семафор слотов создаётся лениво: один `asyncio.Semaphore` нельзя
  переиспользовать между event loop'ами (asyncio/mixins.py).
"""

import asyncio
import contextlib
import logging
import os
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from nicegui import background_tasks

from .texts import tr

logger = logging.getLogger(__name__)

# --- константы пула ---------------------------------------------------------

MAX_PARALLEL_RUNS = 3
MAX_TOTAL_PENDING = 20  # queued + running: предохранитель от бесконечной очереди
FINISHED_HISTORY_LIMIT = 20  # завершённых храним не больше, старейшие вытесняются
STREAM_LINE_LIMIT = 1024 * 1024  # байт на строку вывода (дефолт asyncio 64 KiB рвёт пайп)
MAX_RUN_LINES = 20_000  # строк в RunState.lines; старые отбрасываются (считаются в dropped)
MAX_RUN_CHARS = 10_000_000  # и символов суммарно: одних строк мало, строка бывает до 1 МиБ
KILL_GRACE_SECONDS = 5.0  # от SIGTERM группе до SIGKILL группе

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
PENDING_STATUSES = (QUEUED, RUNNING)

Spawner = Callable[..., Any]
OnLine = Callable[[str], None]


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class RunState:
    """Один прогон: очередь → запуск → финал. Читается UI как есть.

    Доменные поля исходника (kind, env_name, uuid_value) обобщены до
    `label` (заголовок для UI) + `meta` (что угодно доменное, читает вызывающий).
    """

    run_id: str
    argv: list[str]
    label: str = ""
    meta: dict = field(default_factory=dict)
    status: str = QUEUED
    env: dict[str, str] = field(default_factory=dict)  # снимок на момент постановки
    lines: list[str] = field(default_factory=list)  # merged stdout+stderr, newest MAX_RUN_LINES at most
    dropped: int = 0  # early lines trimmed from `lines`; total printed = dropped + len(lines)
    chars: int = 0  # total length of `lines`, for MAX_RUN_CHARS
    process: "asyncio.subprocess.Process | None" = None
    return_code: int | None = None
    created_at: datetime = field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    cancelled: bool = False  # пользователь запросил остановку этого рана
    killer: "asyncio.Task | None" = None  # сторож: SIGKILL группе после KILL_GRACE_SECONDS


# --- модульное состояние (процесс-глобальное, сознательно) ------------------

RUNS: dict[str, RunState] = {}  # insertion-ordered: очередь + активные + история

_SLOTS: asyncio.Semaphore | None = None
_MAX_PARALLEL = MAX_PARALLEL_RUNS


def slots() -> asyncio.Semaphore:
    """Семафор пула; создаётся при первом обращении внутри работающего лупа."""
    global _SLOTS
    if _SLOTS is None:
        _SLOTS = asyncio.Semaphore(_MAX_PARALLEL)
    return _SLOTS


def reset_pool_for_tests(*, max_parallel: int | None = None) -> None:
    """Чистит RUNS и роняет семафор (новый луп — новый семафор). Только для тестов."""
    global _SLOTS, _MAX_PARALLEL
    RUNS.clear()
    _SLOTS = None
    _MAX_PARALLEL = MAX_PARALLEL_RUNS if max_parallel is None else max_parallel


_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def _signal_group(process: "asyncio.subprocess.Process", sig: int) -> None:
    """Шлёт сигнал всей группе процесса (ребёнок — лидер своей сессии); ProcessLookupError глотаем.

    На Windows групп нет: terminate()/kill() только прямому ребёнку.
    """
    try:
        if sys.platform == "win32":
            process.kill() if sig == _SIGKILL else process.terminate()
        else:
            os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:  # macOS: в группе одни зомби; иначе член группы не нашего uid
        logger.debug("signal %s to group %s not permitted", sig, process.pid)


def _group_alive(process: "asyncio.subprocess.Process") -> bool:
    """Есть ли ещё живые члены группы ребёнка (лидер мог выйти, а внук — держать stdout).

    На Windows групп нет: False.
    """
    pid = getattr(process, "pid", None)
    if sys.platform == "win32" or pid is None:
        return False
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # член группы есть, просто не наш uid
        return True
    return True


async def _kill_group_after_grace(process: "asyncio.subprocess.Process") -> None:
    await asyncio.sleep(KILL_GRACE_SECONDS)
    _signal_group(process, _SIGKILL)


def _terminate_with_escalation(state: RunState) -> None:
    """SIGTERM группе + сторож, который через KILL_GRACE_SECONDS добьёт её SIGKILL'ом."""
    process = state.process
    assert process is not None
    _signal_group(process, signal.SIGTERM)
    if state.killer is None:
        try:
            state.killer = asyncio.get_running_loop().create_task(
                _kill_group_after_grace(process))
        except RuntimeError:  # нет лупа: эскалировать некому, остаётся SIGTERM
            pass


async def _stop_group(process: "asyncio.subprocess.Process") -> None:
    """Отмена таски: SIGTERM группе, ждём KILL_GRACE_SECONDS, затем SIGKILL группе."""
    try:
        _signal_group(process, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), KILL_GRACE_SECONDS)
        _signal_group(process, _SIGKILL)  # внуки могли пережить лидера
    except BaseException:  # повторная отмена / KeyboardInterrupt: не оставляем сирот
        _signal_group(process, _SIGKILL)
        raise


def _prune_finished_history() -> None:
    """Держит не больше FINISHED_HISTORY_LIMIT завершённых; queued/running неприкасаемы."""
    finished = [
        run_id for run_id, state in RUNS.items() if state.status not in PENDING_STATUSES
    ]
    for run_id in finished[: max(0, len(finished) - FINISHED_HISTORY_LIMIT)]:
        RUNS.pop(run_id, None)


def submit(
    argv: list[str],
    *,
    label: str = "",
    cwd: "str | Path | None" = None,
    env: dict[str, str] | None = None,
    meta: dict | None = None,
    on_line: OnLine | None = None,
    spawn: Spawner | None = None,
) -> RunState | None:
    """Ставит подпроцесс в очередь и спавнит его жизненный цикл.

    None — очередь переполнена (MAX_TOTAL_PENDING). `argv` — полная командная
    строка (executable + args); `cwd` идёт как есть в subprocess_exec;
    `env`: None и {} — ребёнок наследует окружение родителя; непустой `env` ДОБАВЛЯЕТСЯ
    поверх `os.environ` (merge, совпавшие ключи перекрываются), а не заменяет его.
    Ребёнок стартует лидером новой сессии/группы: отмена шлёт SIGTERM всей группе и через
    KILL_GRACE_SECONDS добивает её SIGKILL;
    `on_line` вызывается на каждую строку merged stdout+stderr (не из ui-контекста
    — см. предупреждение в докстринге модуля).
    """
    if len(queued_runs()) + len(active_runs()) >= MAX_TOTAL_PENDING:
        return None
    state = RunState(
        run_id=uuid4().hex[:8],
        argv=list(argv),
        label=label,
        meta=dict(meta or {}),
        env=dict(env) if env is not None else {},
    )
    RUNS[state.run_id] = state
    _prune_finished_history()
    spawner = spawn if spawn is not None else background_tasks.create
    coro = _run_lifecycle(state, cwd, on_line)
    try:
        spawner(coro, name=f"nicegui-kit-run-{state.run_id}")
    except BaseException:  # no loop etc.: do not leave a phantom queued run
        coro.close()
        RUNS.pop(state.run_id, None)
        raise
    return state


def _append_line(state: RunState, line: str) -> None:
    """Append, keeping `state.lines` within MAX_RUN_LINES and MAX_RUN_CHARS (same list object).

    Trims down to 90% of the cap, so the O(len) delete happens once per thousands of lines.
    """
    lines = state.lines
    lines.append(line)
    state.chars += len(line)
    if len(lines) <= MAX_RUN_LINES and state.chars <= MAX_RUN_CHARS:
        return
    cut = max(0, len(lines) - MAX_RUN_LINES * 9 // 10)
    state.chars -= sum(map(len, lines[:cut]))
    while state.chars > MAX_RUN_CHARS * 9 // 10 and cut < len(lines) - 1:  # keep the newest
        state.chars -= len(lines[cut])
        cut += 1
    del lines[:cut]
    state.dropped += cut


async def _pump_output(state: RunState, on_line: OnLine | None) -> None:
    """Читает merged stdout/stderr построчно в state.lines; опционально шлёт on_line."""
    process = state.process
    assert process is not None and process.stdout is not None
    while True:
        try:
            raw = await process.stdout.readline()
        except ValueError:  # строка > limit: asyncio уже выкинул её из буфера
            _append_line(state, tr("overlong_line"))
            continue
        if not raw:
            break
        line = raw.decode(errors="replace").rstrip("\r\n")  # \r: CRLF on Windows
        _append_line(state, line)
        if on_line is not None:
            try:
                on_line(line)
            except Exception:  # чужой колбэк не должен рвать пайп и гасить процесс
                logger.exception("on_line callback failed for run %s", state.run_id)


async def _run_lifecycle(
    state: RunState, cwd: "str | Path | None", on_line: OnLine | None,
) -> None:
    """Ждёт слот, запускает подпроцесс, качает лог, выставляет финальный статус."""
    try:
        async with slots():
            if state.status == CANCELLED or state.cancelled:
                return  # отменён, пока стоял в очереди — не стартуем вовсе
            await _execute(state, cwd, on_line)
    except Exception as exc:  # a crash is FAILED, not "cancelled by user"
        logger.exception("run %s crashed", state.run_id)
        _append_line(state, tr("spawn_failed", error=repr(exc)))
        state.status = FAILED
    finally:
        _finalize(state)


async def _execute(state: RunState, cwd: "str | Path | None", on_line: OnLine | None) -> None:
    """Слот уже наш: стартуем процесс, читаем вывод до конца, ставим done/failed/cancelled."""
    state.status = RUNNING
    state.started_at = _now()
    try:
        state.process = await asyncio.create_subprocess_exec(
            *state.argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(cwd) if cwd is not None else None,
            env={**os.environ, **state.env} if state.env else None,
            limit=STREAM_LINE_LIMIT,
            start_new_session=True,
        )
    # нет бинарника / cwd / прав, \0 или не-str в argv: это FAILED, а не "остановлено"
    except (OSError, ValueError, TypeError) as exc:
        # WinError 2 has no filename, so name the command ourselves
        error = exc if getattr(exc, "filename", None) or not state.argv else f"{state.argv[0]}: {exc}"
        _append_line(state, tr("spawn_failed", error=error))
        state.status = FAILED
        return
    try:
        if state.cancelled:  # cancel пришёл, пока процесс ещё спавнился
            _terminate_with_escalation(state)
        await _pump_output(state, on_line)
        state.return_code = await state.process.wait()
    except asyncio.CancelledError:
        await _stop_group(state.process)
        raise
    except BaseException:
        _signal_group(state.process, _SIGKILL)
        raise
    finally:
        if state.killer is not None:
            state.killer.cancel()
    if state.cancelled:
        state.status = CANCELLED
    else:
        state.status = DONE if state.return_code == 0 else FAILED


def _finalize(state: RunState) -> None:
    """Отмена таски (teardown NiceGUI, бюджет 2 c) не должна оставлять сироту."""
    process = state.process
    if process is not None and process.returncode is None:
        _signal_group(process, _SIGKILL)  # запасной путь: _execute сюда не довёл
    if state.status in PENDING_STATUSES:
        state.status = CANCELLED
    if state.finished_at is None:
        state.finished_at = _now()


def request_cancel(run_id: str) -> bool:
    """Останавливает ран: queued — сразу, running — сигналом; False если нечего гасить."""
    state = RUNS.get(run_id)
    if state is None or state.status not in PENDING_STATUSES:
        return False
    if state.status == QUEUED:
        state.cancelled = True
        state.status = CANCELLED
        state.finished_at = _now()
        return True
    process = state.process
    if process is None:
        state.cancelled = True
        return True  # ещё спавнится: _execute увидит cancelled и погасит сам
    # лидер мог уже выйти, а внук в его группе — держать stdout: ран ещё жив, гасим группу
    if process.returncode is None or _group_alive(process):
        state.cancelled = True
        _terminate_with_escalation(state)  # статус доставит _run_lifecycle
        return True
    return False  # группа пуста: ран сам завершился, осталось дочитать пайп


# --- хелперы для UI ---------------------------------------------------------


def active_runs() -> list[RunState]:
    return [state for state in RUNS.values() if state.status == RUNNING]


def queued_runs() -> list[RunState]:
    return [state for state in RUNS.values() if state.status == QUEUED]


def live_runs() -> list[RunState]:
    """queued + running, в порядке появления."""
    return [state for state in RUNS.values() if state.status in PENDING_STATUSES]


def all_runs() -> list[RunState]:
    """Всё, что есть в пуле (очередь + активные + история)."""
    return list(RUNS.values())


def queued_position(state: RunState) -> int:
    """1-based позиция в очереди; 0 — ран уже не queued."""
    queued = queued_runs()
    if state not in queued:
        return 0
    return queued.index(state) + 1


def run_duration(state: RunState) -> str:
    """M:SS since the run started; empty while it is still queued."""
    if state.started_at is None:
        return ""
    end = state.finished_at or _now()
    seconds = max(0, int((end - state.started_at).total_seconds()))
    return f"{seconds // 60}:{seconds % 60:02d}"


async def terminate_all_live_processes(grace_seconds: float = 0.0) -> None:
    """Страховка для app.on_shutdown: гасит всё, что ещё дышит.

    `grace_seconds > 0` — после SIGTERM ждёт до `grace_seconds` (бюджет общий на все
    процессы, не на каждый), чтобы ребёнок с graceful-обработчиком успел дописать своё и
    выйти сам. Кто не успел — получает SIGKILL всей группе. При `grace_seconds == 0` ждать и убивать
    нечем: остальное доделает отмена таски (`_stop_group`).

    Корутина, потому что ждать `process.wait()` иначе нечем; `app.on_shutdown` принимает и
    корутину, и это единственное место, где ожидание вообще имеет смысл — оно выполняется
    до того, как NiceGUI начнёт отменять background-таски своим бюджетом ~2 c.
    """
    live = [
        state.process for state in RUNS.values()
        if state.process is not None and state.process.returncode is None
    ]
    for process in live:
        _signal_group(process, signal.SIGTERM)
    if grace_seconds > 0 and live:
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*(process.wait() for process in live),
                                   return_exceptions=True),
                    grace_seconds,
                )
        finally:  # не успели (или нас отменили) — добиваем группы
            for process in live:
                _signal_group(process, _SIGKILL)
