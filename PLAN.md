# План: nicegui-kit

Открытые баги, планы и идеи репозитория. Дата: 2026-11-05. Закрытый пункт удаляется или получает ✅ со ссылкой на коммит.

Номера #N: [docs/plans/2026-11-05-logic-map-fixes.md](docs/plans/2026-11-05-logic-map-fixes.md). Открытых GitHub issues нет.

## Баги

MEDIUM (все в `run_pool.py`):
- [x] ✅ 2026-11-05 #1: `submit` убирает запуск из `RUNS` и пробрасывает исключение, если `spawn` упал; dc2ee4f. (было: при ошибке `spawn` запуск остаётся `queued` в `RUNS` и занимает лимит 20; убрать из `RUNS` или пометить `failed` ([план](docs/plans/2026-11-05-logic-map-fixes.md), `run_pool.py:135`))
- [x] #2: ✅ 2026-11-05 (bc4a587) — непустой `env` теперь мержится поверх `os.environ`, `None`/`{}` наследуют окружение (было: непустой `env` заменял окружение целиком)
- [x] #3: ✅ 2026-11-05 (bc4a587) — отмена шлёт SIGTERM группе и через 5 с SIGKILL; shutdown с `grace_seconds > 0` добивает SIGKILL после бюджета (было: только `terminate()`, игнорирующий SIGTERM ребёнок держал слот)
- [x] #9: ✅ 2026-11-05 (bc4a587 + `request_cancel` для вышедшего лидера) — ребёнок стартует со `start_new_session`, сигналы идут группе через `killpg`; Stop работает и после выхода прямого ребёнка, пока внук держит stdout (было: запуск вечно `running`, Stop не работал)
- [x] ✅ 2026-12-25: `RunState.lines` ограничен `MAX_RUN_LINES` (20 000) и `MAX_RUN_CHARS` (10M), отброшенное считается в `RunState.dropped`; коммита ещё нет. (было: без лимита, 149 МБ на 1M строк, до ~3.4 ГБ на 23 сохранённых запуска ([system-design](docs/system-design.md#risks)))
- [x] ✅ 2026-12-28 Тик монитора отдаёт в `ui.log` весь накопленный хвост по одной строке: 20 000 строк блокируют event loop на ~3.6 с на каждый прогон и вкладку (замер 2026-12-25), хотя DOM оставит 2000; слать не больше `log_max_lines` последних (связано с #10, `run_monitor.py`, `_update_run_view`) Закрыто: `_update_run_view` шлёт не больше `log_max_lines` последних строк, счётчик строк верный.

- [ ] Уязвимости зависимостей (Dependabot, 2026-12-25): `docutils` 0.23.2 и `opentelemetry-api` 1.46.2 обновлены в `uv.lock` (3 алерта из 7). Осталось 4 по `orjson` (#2, #5, #6, #7; 1 критическая, 2 высокие): исправленной версии нет, 3.13.0 последняя. `orjson` тянет NiceGUI: #2 и #7 (запись за границу буфера) срабатывают в `orjson.dumps`, через него идут все данные страницы. Обновить, как выйдет версия новее 3.13.0. Обход для хоста с недоверенными данными: удалить `orjson` из окружения, NiceGUI сам перейдёт на `json` из stdlib (`nicegui/json/__init__.py`)

LOW (по списку, детали в плане):
- [ ] #8 (частично ✅ 2026-11-05: неожиданное исключение в `_execute` теперь `failed` со строкой в логе, пустой argv уже давал `failed`; dc2ee4f): любое неожиданное исключение в `_execute` превращается в `cancelled`; `submit([])` падает с IndexError; нужен `failed` и отказ на пустой argv
- [ ] #7 ✅ 2026-11-05 (`storage_key` через `json.dumps` в `table.py`, dc2ee4f); #4, #5, #6, #10, #11, #12, #13: мелкие дефекты `run_monitor.py`, `table.py`, `theme.py` ([таблица](docs/plans/2026-11-05-logic-map-fixes.md#findings))

## Планы и фичи

- [ ] Порядок правок из плана: 1) #1, #2, #3, #9, #8 в `run_pool.py` с тестами в `tests/test_run_pool.py`; 2) #4, #5, #10, #11, #13 в `run_monitor.py`; 3) #6, #7, #12 в `table.py` / `theme.py` ([план](docs/plans/2026-11-05-logic-map-fixes.md#order-of-work))
- [ ] Каждая находка плана получает ✅ или решение "оставить как есть" с причиной ([план](docs/plans/2026-11-05-logic-map-fixes.md#done-when))
- [ ] В "Known gaps" в `docs/logic-map.md` перечислены все открытые HIGH и MEDIUM находки ([план](docs/plans/2026-11-05-logic-map-fixes.md#done-when))
- [ ] Следующая ступень: сброс лога в файл и пакетная отправка строк за тик (лимит на `lines` сделан 2026-12-25); триггер: RSS хоста > 500 МБ или тик > 250 мс ([system-design, раздел 8](docs/system-design.md#8-summary))

## Идеи

- [ ] Таймаут запуска (общий лимит времени на run) ([system-design](docs/system-design.md#6-scale-and-failure))
- [ ] Персистентность: лог каждого запуска в файл, если запуски должны переживать рестарт хоста ([system-design](docs/system-design.md#5-data))
- [ ] Настоящая очередь задач с отдельным воркером, только если нужна устойчивость к рестарту ([system-design](docs/system-design.md#8-summary))
- [ ] Тик монитора 1 Гц: первое узкое место при x10 вкладок или строк; пакетный push ([system-design](docs/system-design.md#risks), `run_monitor.py:176`)
- [ ] Лимиты ресурсов дочерних процессов (сейчас вне рамок) ([system-design](docs/system-design.md#1-requirements))

## Подробные планы

- [docs/plans/2026-11-05-logic-map-fixes.md](docs/plans/2026-11-05-logic-map-fixes.md): находки карты логики, порядок работ
- [docs/logic-map.md](docs/logic-map.md): как команда становится запуском, все ветки
- [docs/system-design.md](docs/system-design.md): расчёт нагрузки, отказы, риски (2026-11-05)
- Сводка по всем репо: `~/dev/docs/system-design-report-2026-11-05.md`
- [DESIGN.md](DESIGN.md), [docs/api.md](docs/api.md): правила дизайна и публичный API
- [docs/skills-roadmap-2026-11-05.md](docs/skills-roadmap-2026-11-05.md): навыки с рынка вакансий, 1 пункт: Dockerfile + compose для examples/ и образ в release.yml
