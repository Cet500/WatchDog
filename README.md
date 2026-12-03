# WatchDog

WatchDog проверяет, отвечают ли сайт и базы данных, хватает ли места на диске и обновляются ли нужные файлы. Результаты сохраняются в SQLite. При желании можно отдельно собирать метрики хоста и историю процессов или контейнеров.

## Попробовать за один запуск

Понадобится `uv`. Выполните в терминале Windows или Linux.

```bash
git clone https://github.com/Cet500/WatchDog.git
cd WatchDog
uv run --locked --no-dev -m watch_dog once --config examples/watch-dog.toml
uv run --locked --no-dev -m watch_dog status --config examples/watch-dog.toml
```

Первая команда WatchDog проверит свободное место и создаст `data/watch-dog.sqlite3`. Вторая покажет результат. При достаточном свободном месте строка `disk` будет содержать `fresh / ok`. Остальные проверки в примере выключены.

## Настроить под себя

У каждого запускаемого компонента свой TOML. Начните с того компонента, данные которого вам нужны.

| Что хотите видеть | Компонент | Файл конфигурации |
|---|---|---|
| Отвечают ли сайт и базы, хватает ли места | Core | [watch-dog.toml](examples/watch-dog.toml) |
| Как меняются CPU, память, диск и сеть | Metrics | [watch-dog-metrics.toml](examples/watch-dog-metrics.toml) |
| Какие службы, процессы и контейнеры работают | Processes | [watch-dog-processes.toml](examples/watch-dog-processes.toml) |

Для проверок сайта достаточно файла Core. В [справочнике настроек](docs/configuration.md) собраны стартовый TOML и блоки, которые можно добавлять по одному.

1. Создайте свой `watch-dog.toml` по минимальному шаблону и добавьте одну нужную проверку.
2. Запустите `config-check`, затем `once` и `status`, указывая `--config watch-dog.toml`.
3. Когда результат устраивает, запустите `run` с тем же конфигом. Остановить процесс можно через `Ctrl+C`. Чтобы посмотреть предыдущие результаты, используйте `history`.

## Просмотр в терминале

```bash
uv run --locked --no-dev --extra visual -m watch_dog visual --config examples/watch-dog.toml
```

Запускайте после первого `once`. Стрелками выберите проверку, `Enter` откроет подробности, `Esc` вернёт назад, `q` закроет просмотр.

| Дополнительный экран | Параметр Visual | Клавиша |
|---|---|---|
| Системные метрики | `--metrics PATH` к SQLite сборщика | `m` |
| Процессы и контейнеры | `--processes PATH` к SQLite сборщика | `p` |

## Дальше

- [Развёртывание под systemd](docs/deployment.md)
- [Чтение SQLite из своего приложения](docs/contracts/reader-v1.md)
- [Импорт старой истории](docs/configuration.md#импорт-старой-истории)
- [Экспорт истории для DataSaver](docs/integrations/export-selection.md)
- [Документация проекта](docs/README.md)
