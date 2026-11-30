# WatchDog — MWP

Самостоятельный наблюдатель сервисов: конфигурация → периодические проверки → интервальный SQLite-журнал → CLI / чтение из Django.

Системные метрики, процессы и контейнеры собираются отдельными процессами. [Архитектура](docs/architecture.md) · [Интеграция с DataSaver](docs/integrations/README.md)

Текущее состояние и фактические результаты проверок: [progress](docs/progress.md). Постоянные инструкции, планы и временные отчёты разделены; навигация — в [docs/README.md](docs/README.md).

## Быстрый запуск

Python 3.14. Из корня проекта с uv:

```powershell
uv sync --locked --no-dev
uv run --locked --no-dev python -m watch_dog config-check --config examples/watch-dog.toml
uv run --locked --no-dev python -m watch_dog once --config examples/watch-dog.toml
uv run --locked --no-dev python -m watch_dog status --config examples/watch-dog.toml
uv run --locked --no-dev python -m watch_dog history --config examples/watch-dog.toml --json
```

Пример проверяет только свободное место внутри папки WatchDog. Остальные подключения выключены. Первый `once` создаёт `data/watch-dog.sqlite3`; повторный продлевает тот же интервал, если состояние/причина не изменились. Отдельная команда установленного пакета — `watch-dog`; `python main.py` вызывает тот же CLI.

Постоянная работа: `python -m watch_dog run --config PATH`. Ctrl+C останавливает процесс. На Linux предусмотрен SIGTERM; production-запуск — отдельная systemd-служба, см. [развёртывание](docs/deployment.md). Пятиминутный период примера настраивается. Необязательный `log_path` пишет те же текстовые строки старта, прохода и ошибки хранения, что и stderr. Машинный JSON остаётся в stdout.

## Просмотр в терминале

```bash
python -m watch_dog visual --config watch-dog.toml
```

Команда работает в терминале, в том числе через SSH. На Windows установите extra `visual`. Для подключения дополнительных экранов передайте пути к базам сборщиков.

| Экран | Параметр | Клавиша |
|---|---|---|
| Системные метрики | `--metrics PATH` | `m` |
| Процессы и контейнеры | `--processes PATH` | `p` |

Стрелки вверх и вниз выбирают строку, `Enter` открывает подробности, `Esc` возвращает назад, `q` закрывает Visual. На графике метрик стрелки влево и вправо сдвигают отрезок, `+` и `-` меняют масштаб.

## Конфигурация

Команды с TOML ищут настройки в текущей папке. В `.watch-dog-config` можно один раз указать путь к существующему конфигу одной строкой, например `examples/visual-demo.toml`. Если файла с путём нет, используется `watch-dog.toml` в текущей папке. Аргумент `--config PATH` имеет приоритет для одного запуска. Относительные пути внутри TOML по-прежнему отсчитываются от папки самого TOML. Оба локальных файла в корне проекта исключены из Git.

Один TOML на проект. `journal_path`, локальные `path`/`cwd` и `ca_file` разрешаются относительно файла конфигурации. Совпадение проекта проверяется при чтении/записи. Не используйте один журнал для разных проектов.

WatchDog поддерживает компактную и раздельную установку. [Размещение файлов](docs/deployment.md#размещение-файлов)

Примеры конфигурации Linux: [компактная установка](examples/watch-dog-dense.toml) и [раздельная установка](examples/watch-dog-native.toml). Скопируйте подходящий TOML и настройте подключения и пороги.

Основные параметры: `interval_seconds` (по умолчанию 300), `gap_seconds` (600 для такого периода), `timeout_seconds` (5). `gap_seconds` не меньше периода; учитывайте суммарную длительность своих проверок.

Типы проверок:

| kind | Настройки и смысл |
|---|---|
| `disk` | `path`, `min_free_pct` (по умолчанию 10), `min_free_bytes`; предупреждение при нехватке |
| `file` | `path`; ожидаемый файл существует |
| `heartbeat` | `path`, `max_age_seconds`; JSON `{ "updated_at": "2026-11-12T10:00:00Z" }` |
| `http` | `url`, опциональная `expected` строка; 2xx и ожидаемое содержимое |
| `mysql` | `host`, `port`, `user`, `database`, `password_env`; `SELECT 1` |
| `redis` | `host`, `port`, `db`, `user`, `password_env`, `tls`, `ca_file`, `roundtrip` |
| `clickhouse` | `url`, `username`, `password_env`; HTTP `SELECT 1` с проверкой результата |
| `elasticsearch` | `url`, `index`, `username`, `password_env`; состояние кластера и доступность счётчика индекса |
| `command` | `argv` массив, `cwd`, `env` список имён переменных; проектная функциональная проверка |
| `datasaver` | `path` публичного health JSON DataSaver, ожидаемые `project_id` и `instance_id`; политики свежести, destinations, integrity и restore включаются явно. Битый или чужой документ не продлевает зелёный интервал |

У каждой проверки обязательны уникальный `id` и `kind`; есть `enabled`, `timeout_seconds`, `warn_after_ms`. Превышение `warn_after_ms` для успешной пробы даёт `warn/slow_response`; таймаут — `fail/timeout`. `warn` и `fail` не смешиваются. Отсутствующая/устаревшая проба не считается успешной.

Для MySQL/Redis установите extras:

```powershell
uv sync --locked --no-dev --extra mysql --extra redis
uv run --locked --no-dev --extra mysql --extra redis python -m watch_dog once --config PATH
```

Пакет из wheel можно установить в отдельный venv с extras `mysql`, `redis` и `visual` по необходимости. `config-check` проверяет параметры/наличие нужных драйверов, но не соединяется с сервисами. Пароли задаются переменными окружения, а в TOML — только `password_env`. URL с credentials/query запрещён; HTTPS проверяет сертификат, при необходимости задайте `ca_file`. Не вставляйте секреты в команды/аргументы.

При `run`, `once` и `config-check` весь конфиг проверяется до первой пробы: типы, неизвестные поля, уникальность ID, диапазоны и платформенные пределы таймеров, соотношение `gap_seconds >= interval_seconds`, `warn_after_ms <= timeout_seconds * 1000`, URL/порты, переменные окружения и драйверы. Для включённых проверок также проверяются доступность рабочего каталога и исполняемого файла команды, читаемость и корректность файла CA. Команды при этом не запускаются. Аргументы команды не интерпретируются: существование скрипта, переданного интерпретатору, и правильность его внутреннего конфига остаются ответственностью адаптера.

Путь журнала проверяется реальной временной записью: недостающие родительские каталоги создаются, временный файл удаляется; существующая база открывается без изменения содержимого. `config-check` не создаёт SQLite-базу и не проверяет её схему. При запуске наблюдения блокировка, открытие SQLite и проверка схемы/идентичности проекта выполняются до первой пробы. Ошибка конфигурации завершает CLI с кодом 2; ошибка журнала/блокировки — с кодом 3. Диагностика CA/команд не печатает их содержимое, аргументы и значения секретов.

Это проверка предпосылок работы наблюдателя: недоступность сервиса, отсутствие наблюдаемого файла/heartbeat или диска остаются результатами проб, а не запретом запуска. Отключённые проверки и команды чтения `status`/`history` не требуют рабочих runtime-зависимостей; читатели также не делают пробных записей. Успешная проверка при старте не гарантирует сохранения прав и доступности путей в будущем.

Redis по умолчанию только PING. `roundtrip=true` явно разрешает SET/GET уникального ключа с TTL 30 секунд. Elasticsearch basic check не доказывает полноту данных относительно моделей сайта: для этого используйте проектный адаптер и `watch_dog.policies.evaluate_search`.

## Хранение и интерфейс

- Одинаковые status/reason/check-definition продлевают строку; меняющийся текст/latency её не дробит.
- Новые UTC-сутки, другая причина/состояние, изменённая проверка или разрыв больше gap создают строку.
- Интервал заканчивается последней фактической пробой; непрерывная доступность между пробами не обещается.
- Один writer на журнал; read-only читатели работают отдельно. Автоматического удаления истории в MWP нет.
- История по умолчанию выдаёт последние 1000 интервалов; `--limit` до 10000 и `--before-id` позволяют пройти её страницами. `--since`, `--until` принимают aware ISO timestamps, верхняя граница exclusive; пересекающий окно интервал выдаётся целиком.

Схема чтения, пример Django и адаптер: [reader v1](docs/contracts/reader-v1.md), [adapter v1](docs/contracts/adapter-v1.md).

Разовый экспорт истории для DataSaver — отдельная команда, не часть цикла проверок. Поколение задаётся явно, готовый каталог не перезаписывается, псевдоним `latest` не создаётся. Период в `[export]` только записывает внешний ритм владельца. Свежесть копии этой командой не подтверждается. Инструкция выбора поколения: [export v1](docs/integrations/export-selection.md).

```powershell
uv run --locked --no-dev python -m watch_dog export --config PATH --generation 20261126T031500Z
uv run --locked --no-dev python -m watch_dog export-remove --output EXPORT_ROOT --generation 20261126T031500Z
uv run --locked --no-dev python -m watch_dog.metrics export --database METRICS.sqlite3 --output EXPORT_ROOT --generation 20261126T031500Z --project PROJECT --instance metrics
uv run --locked --no-dev python -m watch_dog.processes export --database PROCESSES.sqlite3 --output EXPORT_ROOT --generation 20261126T031500Z --project PROJECT --instance processes
```

## Старая история

Поддерживаются SQLite `service_checks` с булевым `ok` и расширенный вариант `status/latency_ms`. Исходник только читается; отдельный новый журнал:

```powershell
python -m watch_dog import-legacy --source OLD.db --target NEW.db --project example --source-id old-server-2026 --dry-run --json
python -m watch_dog import-legacy --source OLD.db --target NEW.db --project example --source-id old-server-2026 --json
```

Сначала прочитайте dry-run отчёт. При повторном импорте сохраняйте тот же source-id: строки не дублируются. Изменённая уже импортированная строка — conflict. Ошибочные строки перечисляются в отчёте (первые 100), итоговые количества полные. Код выхода 4 означает rejects/conflicts и требует внимания; валидные строки могли быть импортированы. Источники не удаляются и не переписываются. Изменение периода/gap при продолжении того же source-id не предназначено для перегруппировки уже импортированных данных.

Исторические timezone-naive строки из этих старых схем считаются UTC. Невозможно восстановить недостающие latency или warn из булева журнала. В основном reader detail ограничен 2000 символами; полный исходный JSON каждой строки сохранён в локальном `imports.raw_json` вместе с digest. Источники могут содержать старые чувствительные пояснения — выдавайте доступ к архиву только администраторам.

## Фактическая проверка

```powershell
uv sync --locked --all-extras --group dev
uv run --locked --all-extras --group dev python -W error::ResourceWarning tools/verify.py
```

`artifacts/verification/local/manifest.json`, `tests.log`, `junit.xml` содержат реальные результаты. Если хотя бы один тест пропущен, проверка не выдаёт PASS. Для полного набора нужны обе extras и dev-группа; узкие core-тесты без сторонних библиотек: `python -m unittest tests.unit.test_core -v`. Структура групп и команды выборочного запуска — в [tests/README.md](tests/README.md).

Локальные тесты покрывают реальную SQLite, отдельные процессы, зависания/лимиты вывода, loopback HTTP, read-only Django ORM, ORM-адаптер и возобновление прерванного legacy-импорта. Дополнительно есть `--suite live --profile all` для настоящих MySQL/Redis/ES/CH в двух изолированных Docker-профилях и Linux-образ local suite. Отдельный `--suite linux` проверяет настоящую тестовую systemd-службу; на Windows он честно возвращает BLOCKED. Команды, точные границы доказательств и правила очистки: [фактическая приёмка](docs/verification.md). Production-подключение сайтов остаётся отдельным шагом.
