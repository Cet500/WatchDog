# Настройки WatchDog

## С чего начать

Core запускает проверки сервисов. Metrics собирает числовые показатели хоста. Processes ведёт историю процессов, служб и контейнеров. Запускайте нужные компоненты отдельно. У каждого свой TOML и свой файл SQLite. Visual открывает эти данные по путям к базам и отдельного TOML не требует.

Если передаёте `--config`, относительные пути внутри TOML считаются от каталога самого файла. Поэтому `data/...` в конфиге из `examples/` и в его копии в корне могут указывать на разные каталоги. Без `--config` компоненты ищут свои файлы в текущем каталоге. Для Core путь по умолчанию можно указать одной строкой в `.watch-dog-config`.

## Core — проверки сервисов

Сохраните этот минимальный пример под именем `watch-dog.toml` в корне проекта.

```toml
project_id = "my-project"
journal_path = "data/watch-dog.sqlite3"
interval_seconds = 60
timeout_seconds = 5

[[checks]]
id = "disk-space"
kind = "disk"
path = "."
min_free_pct = 10
```

Добавляйте проверки блоками `[[checks]]` с уникальными `id`. У каждой можно задать `timeout_seconds`, порог предупреждения `warn_after_ms` или временно выключить её через `enabled = false`. Порог предупреждения задаётся в миллисекундах и ограничен таймаутом. `gap_seconds` определяет, когда наблюдение устаревает, по умолчанию это два интервала. Для текстового лога задайте `log_path` в начале файла.

После изменения конфига проверьте его и выполните один пробный проход.

```bash
uv run --locked --no-dev -m watch_dog config-check --config watch-dog.toml
uv run --locked --no-dev -m watch_dog once --config watch-dog.toml
uv run --locked --no-dev -m watch_dog status --config watch-dog.toml
```

`config-check` проверяет поля, пути, доступ к каталогу журнала и наличие необходимых драйверов и переменных окружения. Саму связь с сервисами проверяет `once`. Пароли передавайте через переменные окружения, в TOML пишите их имена в `password_env`. При использовании MySQL или Redis добавляйте `--extra mysql` или `--extra redis` после `uv run` в команды запуска и проверки.

### Реестр проверок

| Что нужно проверить | `kind` | Что указать |
|---|---|---|
| Свободное место | `disk` | `path`, порог `min_free_pct` или `min_free_bytes` |
| Наличие файла | `file` | `path` |
| Свежесть сигнала от фоновой задачи | `heartbeat` | `path` к JSON с `updated_at` в RFC 3339, `max_age_seconds` |
| Ответ сайта, Nginx или API | `http` | `url`, при необходимости `expected` с фрагментом ответа |
| Запрос к MySQL | `mysql` | `host`, `port`, `user`, `database`, `password_env` |
| Ответ Redis | `redis` | `host`, `port`, при необходимости `db`, данные входа и `tls` |
| Запрос к ClickHouse | `clickhouse` | `url` HTTP-интерфейса, при необходимости `username` и `password_env` |
| Кластер и индекс Elasticsearch | `elasticsearch` | `url`, `index`, при необходимости `username` и `password_env` |
| Собственная проверка приложения | `command` | `argv` с программой и аргументами, при необходимости `cwd` и `env` |
| Состояние резервного копирования | `datasaver` | `path` к Health v1, ожидаемые `project_id` и `instance_id` |

[Готовые блоки для баз и DataSaver](../examples/watch-dog.toml) даны с `enabled = false`. Скопируйте нужный блок, укажите свои параметры и включите его. Redis по умолчанию выполняет PING. Включение `roundtrip = true` добавляет запись и чтение временного ключа.

PostgreSQL и MongoDB можно проверять через `command` с собственным скриптом. У скрипта должен быть ответ в формате [адаптера v1](contracts/adapter-v1.md). Есть [пример адаптера](../examples/adapter.py).

### Пример — отвечает ли Nginx

```toml
[[checks]]
id = "nginx-http"
kind = "http"
url = "http://127.0.0.1/health"
```

Подставьте путь, на который должен отвечать ваш Nginx. Чтобы проверить прохождение запроса до приложения, используйте маршрут приложения. Проверка процесса Nginx настраивается отдельно в Processes.

### Файлы и собственные проверки

Проверка наличия файла.

```toml
[[checks]]
id = "ready-file"
kind = "file"
path = "data/ready.flag"
```

Проверка свежести отметки от фоновой задачи.

```toml
[[checks]]
id = "job-heartbeat"
kind = "heartbeat"
path = "data/job-heartbeat.json"
max_age_seconds = 180
```

Фоновая задача обновляет `updated_at` в JSON, например `{"updated_at":"2026-01-01T12:00:00Z"}`. Записывайте фактическое время её работы.

Пример запуска адаптера из корня репозитория.

```toml
[[checks]]
id = "application-probe"
kind = "command"
argv = ["python", "-m", "examples.adapter"]
cwd = "."
```

Для своей проверки подставьте команду, которая возвращает [JSON адаптера](contracts/adapter-v1.md).

## Metrics — показатели хоста

Возьмите [watch-dog-metrics.toml](../examples/watch-dog-metrics.toml). В `[storage]` задаются путь SQLite, срок хранения и ступени укрупнения истории. У каждой группы есть `enabled` и `interval_seconds`. По умолчанию группы включены. Чтобы отключить группу, задайте `enabled = false`.

| Секция | Что собирает | Дополнительные настройки |
|---|---|---|
| `[cpu]` | Общую загрузку CPU | |
| `[cores]` | Загрузку по ядрам | |
| `[memory]` | Занятую и доступную RAM | |
| `[swap]` | Занятое место в swap | |
| `[swap_activity]` | Скорость обмена со swap | |
| `[volumes]` | Доступность и свободное место на локальных томах | `include` |
| `[disk]` | Скорость и задержку дискового ввода-вывода | `include` |
| `[network]` | Трафик и ошибки интерфейсов, сводки внешней сети и Docker | `include`, `external`, `docker` |
| `[temperature]` | Температуру доступных датчиков | `exclude` |
| `[smart]` | SMART доступных устройств | Требуется `smartctl` и доступ к дискам |

Например, чтобы опрашивать память каждые 10 секунд, измените существующий блок `[memory]`.

```toml
[memory]
enabled = true
interval_seconds = 10
```

Запустите сборщик в отдельном терминале. Следующая команда использует конфиг, скопированный в корень проекта.

```bash
uv run --locked --no-dev --extra metrics -m watch_dog.metrics run --config watch-dog-metrics.toml
```

Чтобы открыть экран метрик, передайте Visual `--metrics data/watch-dog-metrics.sqlite3` и нажмите `m`. Этот путь подходит для скопированного примера с неизменённым `[storage].path`. Поля базы и единицы измерения описаны в [контракте чтения метрик](contracts/metrics-reader-v1.md).

## Processes — службы, процессы и контейнеры

Возьмите [watch-dog-processes.toml](../examples/watch-dog-processes.toml). Настройте `project_id` и путь SQLite в `[storage]`. По умолчанию `host_id` определяется по имени компьютера. В примере задано значение `localhost`, его можно заменить или убрать.

| Секция | Что настраивает |
|---|---|
| `[storage]` | Путь SQLite и сроки хранения снимков, событий и измерений |
| `[tracked]` | Период и таймаут опроса объектов из `[[rules]]` |
| `[census]` | Период и таймаут фонового снимка процессов хоста |
| `[docker]` | Опрос локального Docker и предел параллельных запросов |
| `[[rules]]` | Один наблюдаемый объект с уникальным `id` |

Оставьте включённой хотя бы одну секцию из `[tracked]`, `[census]` и `[docker]`. Если Docker не нужен, выставьте `enabled = false` в `[docker]`.

### Пример — работает ли служба Nginx на Linux

Добавьте правило или отредактируйте выключенное правило `nginx` из примера.

```toml
[[rules]]
id = "nginx"
systemd_unit = "nginx.service"
enabled = true
```

На Windows вместо `systemd_unit` задайте абсолютный путь к программе, например `executable = 'C:\Apps\nginx\nginx.exe'`. Наблюдение за службой или процессом показывает его состояние и историю.

```bash
uv run --locked --no-dev --extra metrics -m watch_dog.processes run --config watch-dog-processes.toml
```

Чтобы открыть экран процессов, передайте Visual `--processes data/watch-dog-processes.sqlite3` и нажмите `p`. Поля базы описаны в [контракте чтения процессов](contracts/processes-reader-v1.md).

## Реестр полей в JSON

```bash
uv run --locked --no-dev -m watch_dog config-catalog
```

Для каждого компонента команда возвращает имя файла по умолчанию, допустимые поля верхнего уровня и поля каждой таблицы. Для Core она также перечисляет дополнительные поля каждого `kind` в `check_kinds`. Общие поля проверок перечислены в `tables.checks`. Команда работает в любой папке, где доступен установленный WatchDog, и выводит только структуру настроек.

## Смотреть историю

`status` показывает последнее состояние, `history` — интервалы наблюдений. Чтобы получить JSON, добавьте `--json`.

```bash
uv run --locked --no-dev -m watch_dog history --config watch-dog.toml --limit 50
```

`--since` и `--until` принимают отметки времени с часовым поясом. `--before-id` позволяет запросить более старую страницу по ID интервала. [Схема журнала](contracts/reader-v1.md)

## Импорт старой истории

`import-legacy` читает SQLite с таблицей `service_checks`: булевым `ok` или полями `status` и `latency_ms`. Укажите отдельный выходной файл. Сначала проверьте отчёт с `--dry-run`, затем повторите команду без этого параметра.

```bash
uv run --locked --no-dev -m watch_dog import-legacy --source OLD.db --target NEW.db --project my-project --source-id old-server --dry-run --json
```

При повторном импорте одного источника используйте тот же `--source-id`, чтобы сохранить защиту от дублей. Старые даты без часового пояса трактуются как UTC. Код 4 означает, что есть отклонённые или конфликтующие записи. Корректные строки могли быть импортированы.
