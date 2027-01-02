# Фактическая приёмка WatchDog

Проверки разделены на независимые уровни. PASS одного уровня не заменяет остальные. Тестовые сервисы и данные сайтов здесь не используются.

Группы исходников тестов и команды выборочного запуска описаны в [tests/README.md](../tests/README.md). Общий локальный gate автоматически обнаруживает тесты во всех группах.

## Local

Быстро проверить первый запуск, CLI, редактор и экраны без серверного окружения можно из корня клона.

```bash
uv run --locked --all-extras --group dev python -m unittest tests.unit.test_config_check tests.unit.test_config_editor tests.unit.test_visual tests.unit.test_metrics_screen tests.unit.test_processes_screen
```

Полная локальная проверка использует строгое условие успеха. Пропущенные тесты тоже требуют разбора.

```powershell
uv sync --locked --all-extras --group dev
uv run --locked --all-extras --group dev python -W error::ResourceWarning tools/verify.py --suite local
```

Проверяются настоящие SQLite, subprocess, loopback HTTP, read-only Django ORM и отдельный ORM-адаптер. В частности, импорт прерывается в процессе, затем возобновляется: второй запуск обязан одновременно пропустить уже записанные строки и импортировать оставшиеся; исходник и итоговый счётчик сверяются кодом.

## Live — Docker

```powershell
uv run --locked --all-extras --group dev python -W error::ResourceWarning tools/verify.py --suite live --profile all --output artifacts/verification/live-current
```

Нужен доступ к Docker engine. Команда создаёт случайный Compose project `wdtest-<uuid>`, использует только loopback-порты и временные контейнерные данные, затем выполняет project-scoped `down --volumes`. Конфигурации сайтов, их сети/контейнеры/тома и docker.sock не монтируются. Базы не сохраняются между профилями.

| profile | MySQL | Redis | Elasticsearch | ClickHouse |
|---|---|---|---|---|
| baseline | 8.4 | 7.4-alpine | 8.17.0 | 24.8-alpine |
| current | 9.7 | 8.10-alpine | 9.5.3 | 26.8-alpine |

Версии взяты из прочитанных конфигураций сестринских проектов, а не выбраны как рекомендация обновления. Manifest сохраняет tag, image id и registry digests, а также версию Docker. Перед запуском убедитесь, что ресурсов достаточно примерно для четырёх тестовых сервисов; одновременно работает один профиль. Образы остаются в Docker cache для повторяемости.

Проверки: реальные запросы и неверные credentials; конкурентные Redis SET/GET с уникальными TTL-ключами; отсутствие/пустота/наполнение ES-индекса и yellow-кластер; один работающий WatchDog-демон во время последовательной остановки/восстановления каждого сервиса. Демон должен оставаться живым, писать fail/ok целевого сервиса и продолжать наращивать наблюдения остальных. История сверяется SQL/reader, не глазами.

Готовность фикстур устанавливается отдельными нативными запросами, без функций WatchDog. Поэтому ошибка проверяемого кода на готовом сервисе даёт FAIL, а не «среда недоступна». Нет Docker/драйверов/образа или сервис не поднялся до начала тестов — BLOCKED. Ошибка очистки стенда — FAIL и явное указание имени проекта; остальные ресурсы Docker не очищаются.

Порты выбираются свободными один раз и явно закрепляются в Compose. `published=0` не используется для окончательного прогона: он может изменить адрес после stop/start.

## Linux без systemd

Экспорт pinned зависимостей:

```powershell
uv export --locked --all-extras --group dev --no-emit-project --format requirements-txt --output-file tests/services/requirements-linux.txt
docker build --file tests/services/Dockerfile.linux --tag watchdog-acceptance-linux:local .
```

Затем запустить образ без привилегий и внешней сети, примонтировав только заранее созданную папку отчёта в `/evidence`:

```powershell
docker run --rm --network none --memory 1g --cpus 2 --mount type=bind,source=C:\work\WatchDog\artifacts\verification\linux-process,target=/evidence watchdog-acceptance-linux:local
```

Это исполнение local suite на Linux, включая POSIX process groups, сигналы/блокировки, импорт и Django. Оно НЕ доказывает работу systemd. `.dockerignore` исключает venv/cache/artifacts/данные/Git из контекста. Зависимости ставятся из экспортированного lock с проверкой hashes.

## Настоящий systemd

```sh
python tools/verify.py --suite linux \
  --unit watch-dog-acceptance-fixture.service \
  --config /absolute/path/acceptance.toml \
  --journal /absolute/path/acceptance.sqlite3 \
  --output artifacts/verification/systemd
```

Команда намеренно завершает MainPID **заранее созданной тестовой службы** и проверяет автоматический restart. Ничего не устанавливает и не меняет настройки ОС. Её нельзя применять к production-службе.

Условия: настоящий Linux/systemd с pidfd; unit с именем `watch-dog-acceptance-*.service`, уже active, Restart=on-failure/always, KillMode=control-group; конфиг project_id=`acceptance-*`, interval_seconds <=5, отдельный журнал, первая запись уже есть. Аргументы процесса строго: `python -m watch_dog run --config /absolute/path`, либо установленный `watch-dog run --config /absolute/path`. Дополнительные/повторные/сокращённые флаги и относительный config запрещены. Фактические project/journal и argv проверяются перед сигналом; pidfd предотвращает отправку сигнала переиспользованному PID.

PASS требует нового проверенного MainPID и роста samples_count **после отдельного baseline нового процесса**, при сохранении этого PID. Запись старого процесса между измерениями не засчитывается. Нет подходящего Linux/systemd/фикстуры — BLOCKED, не PASS. Доступ к гипервизору или privileged Docker ради этого не требуется и автоматически не запрашивается.

## Отчёты

Каждый реальный test suite сохраняет `tests.log`, `junit.xml` и `manifest.json`; live — дополнительно отчёт/cleanup каждого профиля. Код выхода: 0 PASS, 1 FAIL, 2 BLOCKED для live/systemd. У local пропуски не дают PASS. Прерванные/неуспешные промежуточные прогоны не являются приёмкой; используйте итоговый подтверждённый отчёт из журнала реализации.

При подключении к проекту отдельно проверяют его TLS/mTLS, прикладные фильтры, права и нагрузку.

Текущие подтверждённые результаты и точные итоговые пути артефактов: [состояние](progress.md). На Windows у SQLite при старте после аварийного выхода writer возможен временный IOERR_TRUNCATE: применяется только точечный ограниченный retry открытия, а не сокрытие дисковых ошибок или изменение схемы хранения.

## Локальная проверка диагностики

Из корня клона запустите [проверки версий](versioning.md#перед-выпуском), статуса, времени измерения и совместимости старой базы.

```bash
uv run --locked --all-extras --group dev python -m unittest tests.unit.test_component_versions
uv run --locked --all-extras --group dev python -m unittest discover -s tests/unit -p "test_diagnostics*.py"
uv run --locked --all-extras --group dev python -m unittest tests.unit.test_build_info tests.unit.test_metrics_precise_view tests.unit.test_metrics_timestamp_sampling tests.unit.test_metrics_timestamp_errors tests.unit.test_metrics_timestamp_upgrade tests.unit.test_metrics_host_timestamps tests.unit.test_metrics_rate_timestamps
```

Пример с двумя терминалами и ожидаемые состояния приведены в [руководстве](diagnostics.md). Для проверки аварийного завершения используйте отдельный временный экземпляр с собственной SQLite. До запуска сохраните путь к ней, после запуска сверьте PID и `writer.started_at`. Сразу после принудительной остановки допустим `fresh`. Спустя более 180 секунд с последнего `updated_at` ожидается `stale`. После перезапуска проверьте новый `started_at` и рост `cycles`. Завершите пробный экземпляр штатно, проверьте `stopped` и `PRAGMA integrity_check` на его базе.
