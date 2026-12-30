# Тесты WatchDog

- `unit/` — конфигурация, модель состояний, интервальное хранение, политики, классификация ошибок драйверов и legacy-формат. Могут использовать временные файлы и настоящую SQLite; это не только тесты с mock.
- `runtime/` — выполнение процессов, таймауты, CLI, равноправие точек входа, аварийное завершение и возобновление. Регрессии, затрагивающие несколько этих механизмов, находятся здесь же.
- `integration/` — Django reader/adapter и реальные сервисные сценарии. `test_django_*.py` входят в локальный набор; `live_services.py` запускается отдельно через live-gate.
- `acceptance/` — тесты самих средств приёмки: готовность стенда, ограничения systemd-smoke и честная классификация PASS/FAIL/BLOCKED. Они не заменяют реальную Linux/systemd-приёмку.
- `services/` — Docker Compose, Dockerfile и зависимости тестовых стендов.

Из корня клона установите зависимости и запустите все локальные тесты с отчётом.

```bash
uv sync --locked --all-extras --group dev
uv run --no-sync python -W error::ResourceWarning tools/verify.py --suite local
```

Обычное обнаружение всех локальных тестов:

```bash
uv run --no-sync python -m unittest discover -s tests -t . -v
```

Отдельная группа или файл:

```bash
uv run --no-sync python -m unittest discover -s tests/runtime -t . -v
uv run --no-sync python -m unittest tests.unit.test_core -v
uv run --no-sync python -m unittest tests.unit.test_config_check -v
```

Для полного набора нужны dev-зависимости и extras. Подробные команды live/Linux-проверок: [приёмка](../docs/verification.md). Сырые результаты и отчёты складываются в `artifacts/verification/`, а не рядом с исходниками тестов.
