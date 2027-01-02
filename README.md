# WatchDog

WatchDog проверяет, отвечают ли сайт и базы данных, хватает ли места на диске и обновляются ли нужные файлы. История остаётся в локальных SQLite. Её можно открыть в терминале или читать из своего приложения.

## Первое наблюдение

Скачайте [WatchDog 1.0.0](https://github.com/Cet500/WatchDog/releases/tag/v1.0.0) в формате ZIP или tar.gz, [сверьте SHA-256](docs/release-1.0.0.md) и откройте распакованную папку `WatchDog-1.0.0`. Если предпочитаете Git, получите тот же выпуск этими командами.

```bash
git clone --branch v1.0.0 --depth 1 https://github.com/Cet500/WatchDog.git
cd WatchDog
```

Для Windows и Linux нужны [uv](https://docs.astral.sh/uv/getting-started/installation/) и Python 3.14 или новее. При первом запуске uv может скачать интерпретатор и зависимости. Выполняйте команды из корня распакованного архива или клона.

```bash
uv run --locked --no-dev -m watch_dog version
uv run --locked --no-dev -m watch_dog config-check --config examples/watch-dog.toml
uv run --locked --no-dev -m watch_dog once --config examples/watch-dog.toml
uv run --locked --no-dev -m watch_dog status --config examples/watch-dog.toml
```

В чистом клоне укажите `--config examples/watch-dog.toml`. После `config-check` может появиться каталог `data/`. Первую запись в `data/watch-dog.sqlite3` делает `once`, когда проверяет свободное место на разделе с проектом. Для этой проверки достаточно локального компьютера. В выводе `status` найдите `journal=ready` и строку `disk`. При достаточном свободном месте результат выглядит примерно так.

```text
example: journal=ready
disk: fresh / ok / space_ok / free_bytes=214885048320; free_pct=21.5
```

`fresh` означает, что измерение свежее, `ok` — что проверка прошла. Остальные строки `disabled` показывают выключенные примеры. Код выхода `0` у `once` означает, что проход выполнен. Даже отказ сайта может быть успешно записан как `fail`.

## Версия и диагностика

`version` показывает версию WatchDog, коммит и таблицу компонентов. Для короткого ответа в одну строку используйте `--version`. Если уже настроили окружение со всеми дополнениями, замените `--locked --no-dev` на `--no-sync`.

```bash
uv run --locked --no-dev -m watch_dog version
uv run --locked --no-dev -m watch_dog version --json
uv run --locked --no-dev -m watch_dog diagnostics --config examples/watch-dog.toml --json
```

После обновления сравните `component_version` у клиента с `writer.component_version` у работающего сборщика. В чистом примере после `once` ожидается `state=missing`. Снимки публикует `run`.

- [Как читать версии и решать, что обновить](docs/versioning.md)
- [Диагностика запущенной службы, пропуски и ошибки записи](docs/diagnostics.md)
- [Как проверить частоту CPU по времени до микросекунд](docs/contracts/metrics-reader-v1.md#время-последнего-измерения)

## Просмотр в терминале

```bash
uv run --locked --no-dev --extra visual -m watch_dog visual --config examples/watch-dog.toml
```

Стрелками выберите `disk`, нажмите `Enter` для подробностей и истории. `Esc` вернёт к списку, `q` закроет просмотр. Visual читает сохранённые результаты. Для постоянных измерений запустите `run` вместо `once` в другом терминале.

**Хотите сразу увидеть график?** Команда ниже создаст отдельные демонстрационные данные в `data/metrics-visual-demo/run-…` и откроет Visual. Нажмите `m`. Ждать накопления истории не нужно.

```bash
uv run --locked --no-dev --extra visual -m tools.make_metrics_visual_demo --view
```

## Настроить под себя

У каждого сборщика свой TOML и своя база. Запускайте только нужные компоненты.

| Что наблюдать | Компонент | Примеры |
|---|---|---|
| Сайт, базы данных, место на диске, файлы | Core | [Основные проверки](examples/watch-dog.toml) · [Файл готовности](examples/watch-dog-file.toml) |
| Нагрузку CPU, память, диск и сеть | Metrics | [Короткий запуск](examples/metrics-live.toml) · [Настройки хранения](examples/watch-dog-metrics.toml) · [Windows](examples/metrics-minimal.toml) · [Linux](examples/metrics-minimal-linux.toml) |
| Программы, службы и контейнеры | Processes | [Без Docker](examples/processes-live.toml) · [Правила и Docker](examples/watch-dog-processes.toml) · [Три службы WatchDog на Linux](examples/watch-dog-self-linux.md) |

В [практикуме](docs/first-run.md) можно воспроизвести отказ и восстановление, настроить свою проверку через редактор и открыть все три базы в одном Visual. Там же есть пример чтения JSON для внешнего агента.

- [Небольшой VPS](docs/small-vps.md) с Core и Metrics или [рабочая станция Windows](tools/workstation/README.md)
- [Компактный JSON для админки](docs/integrations/admin-panel.md) и [возраст результата внешней проверки](docs/first-run.md#возраст-внешнего-результата)
- [Обновление на выбранную версию и откат](docs/releases.md)
- [Справочник настроек](docs/configuration.md) и [развёртывание под systemd](docs/deployment.md)
- [Чтение SQLite из своего приложения](docs/contracts/reader-v1.md) и [импорт старой истории](docs/configuration.md#импорт-старой-истории)
- [Экспорт истории для DataSaver](docs/integrations/export-selection.md)
- [Локальные тесты](docs/verification.md#local) и [вся документация](docs/README.md)
