# Выбор поколения export v1

Публикация и выбор каталога по [Export v1](watchdog-export-v1.md).

Первый предмет совместной приёмки — основная история проверок. Метрики и процессы публикуются отдельными поколениями и в этот первый предмет не входят, пока стороны отдельно не расширят объём.

## Что выбирать

Поколение — один каталог, который владелец называет в `--generation`. Имя состоит из букв, цифр, точки, `_` и `-`. Имя `latest` отклоняется. Каталог содержит только обычные файлы `snapshot.sqlite` и `export.json`.

DataSaver нужно передать полный путь этого каталога, например `/home/user/WatchDog/exports/20261126T031500Z`. Искать последний каталог, переходить по ссылке `latest` или подставлять другое поколение между двумя файлами нельзя: договор v1 этого не обещает.

`export.json` называет то же `export_id`, что и каталог, и хранит `project_id`, `instance_id`, размер и SHA-256 снимка. Для основной истории `project_id` берётся из журнала и должен совпасть с ним. `instance_id` задаёт установка:

| База | Откуда путь | Рекомендуемый `instance_id` |
|---|---|---|
| Проверки | `journal_path` конфигурации WatchDog | значение `[export].instance_id`, в примерах `checks` |
| Метрики | SQLite сборщика метрик | `metrics` |
| Процессы и контейнеры | SQLite сборщика процессов | `processes` |

У метрик в самой базе нет `project_id`: в манифест попадает идентификатор, названный в команде. У процессов он сверяется с базой.

## Как опубликовать основную историю

В чистом клоне нет корневого `watch-dog.toml` и нет журнала. Пример [watch-dog.toml](../../examples/watch-dog.toml) уже содержит `[export].instance_id` и `[export].root`. Относительные пути считаются от файла конфигурации: журнал будет `data/watch-dog.sqlite3`, поколение появится в `examples/exports/`. Сначала запишите журнал, затем опубликуйте поколение. Команды выполняйте из корня клона.

```bash
uv run --locked --no-dev -m watch_dog once --config examples/watch-dog.toml
uv run --locked --no-dev -m watch_dog export --config examples/watch-dog.toml --generation 20261126T031500Z
```

Без журнала `export` завершается ошибкой чтения исходной базы. `--output` и `--instance` перекрывают конфигурацию на один запуск. Успех печатает JSON попытки с `outcome=complete` и путём каталога. `freshness` в этом ответе всегда `unchecked`: команда не оценивает свежесть наблюдений и не считает копию резервной. `period_seconds` только повторяет ритм, который владелец выполняет сам; демон экспорта не запускается.

Повтор того же имени не перезаписывает готовый каталог. Ошибка до переименования не удаляет и не изменяет уже готовое поколение. Неопубликованный строительный каталог `.building-<имя>` к чтению DataSaver не предназначен.

Отдельные базы экспортируются только после того, как сборщик уже записал свой SQLite. В чистом клоне этих файлов нет. Пути ниже соответствуют примерам в `examples/`: `[storage].path` считается от каталога TOML.

```bash
uv run --locked --no-dev -m watch_dog.metrics export --database examples/data/watch-dog-metrics.sqlite3 --output exports/metrics --generation 20261126T031500Z --project example --instance metrics
uv run --locked --no-dev -m watch_dog.processes export --database examples/data/watch-dog-processes.sqlite3 --output exports/processes --generation 20261126T031500Z --project example --instance processes
```

Их каталоги должны быть разными. Общий `latest` не создаётся.

## Как убрать одно поколение

Перед удалением убедитесь, что DataSaver завершил чтение поколения. После публикации примера выше каталог поколения лежит в `examples/exports`.

```bash
uv run --locked --no-dev -m watch_dog export-remove --output examples/exports --generation 20261126T031500Z
```

Команда удаляет один каталог, чьё имя совпадает с `export_id` и в котором нет посторонних файлов и ссылок. Срок хранения ничего не удаляет сам.
