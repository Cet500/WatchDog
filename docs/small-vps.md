# Небольшой Ubuntu VPS

Профиль для сайта на сервере с двумя ядрами и 4 ГБ памяти. Запустите только нужные сборщики. Права администратора для учебного запуска не требуются.

| Сборщик | Что включено | Учебная база |
|---|---|---|
| [Core](../examples/small-vps/core.toml) | Место на `/` каждые 300 секунд. Проверка `site` выключена до настройки URL. | `data/small-vps/checks.sqlite3` |
| [Metrics](../examples/small-vps/metrics.toml) | CPU, память и swap каждые 60 секунд, том `/` каждые 300 секунд. | `data/small-vps/metrics.sqlite3` |

Processes в этом профиле не запускается. Оставьте `enabled = false` у ненужных групп Metrics. При удалении секции могут вернуться значения по умолчанию и сбор включится.

## Первый проход

Команды выполняются из [клона WatchDog](../README.md#первое-наблюдение) в отдельном окружении. Для одного Core уберите `--extra metrics` и пропустите команды Metrics. После `uv sync` используйте `--no-sync` или запускайте `.venv/bin/python` напрямую, чтобы сохранить нужные зависимости.

```bash
uv sync --locked --no-dev --extra metrics
uv run --no-sync -m watch_dog config-check --config examples/small-vps/core.toml --json
uv run --no-sync -m watch_dog config-check metrics --config examples/small-vps/metrics.toml --json
uv run --no-sync -m watch_dog once --config examples/small-vps/core.toml
uv run --no-sync -m watch_dog status --config examples/small-vps/core.toml --compact
```

Ожидайте `journal_state=ready`. В `checks` две строки. У `disk` при достаточном свободном месте будут `fresh` и `ok`. У `site` ожидайте `disabled`. Для следующих команд панели сохраните путь `examples/small-vps/core.toml`, пока не подготовите собственный TOML. Подробности и ошибки — в [контракте панели](integrations/admin-panel.md). Для постоянного сбора запустите в разных терминалах по одной команде. Дождитесь хотя бы двух интервалов CPU. Остановить каждый процесс можно клавишами `Ctrl+C`.

```bash
.venv/bin/python -m watch_dog run --config examples/small-vps/core.toml
.venv/bin/python -m watch_dog.metrics run --config examples/small-vps/metrics.toml
```

Для просмотра откройте третье окно, выполните `.venv/bin/python -m watch_dog visual --config examples/small-vps/core.toml --metrics data/small-vps/metrics.sqlite3` и нажмите `m`. Для Linux достаточно штатного терминала с curses.

## Рабочие пути и systemd

1. Храните собственные TOML и базы вне сменяемого каталога кода. Перед переносом замените `journal_path` и `[storage].path` на абсолютные пути в доступных каталогах. Подставьте реальный домашний каталог целиком. Относительные пути вычисляются от TOML. Для продолжения существующей истории сохраните её `project_id` и укажите прежнюю базу.
2. Возьмите [Core unit](../examples/small-vps/watch-dog.service) и [Metrics unit](../examples/small-vps/watch-dog-metrics.service). Подготовьте свои копии в `~/.config/systemd/user/`. Проверьте, нет ли там одноимённых файлов. В шаблонах код лежит в `%h/WatchDog`, а `--config` указывает на TOML внутри клона. Подставьте свои пути в `WorkingDirectory`, интерпретатор и `--config` в `ExecStart`. Перепроверьте рабочие TOML командой `config-check`.
3. Остановите ручные запуски на тех же базах. Убедитесь, что на каждый путь SQLite приходится один писатель. Из сеанса пользователя, которому принадлежат файлы, выполните команды ниже. Если нужен только Core, уберите второй unit.

```bash
systemctl --user daemon-reload
systemctl --user enable --now watch-dog.service watch-dog-metrics.service
systemctl --user status watch-dog.service watch-dog-metrics.service
loginctl show-user "$USER" -p Linger
```

Для работы после завершения последнего сеанса и до входа после перезагрузки проверьте `Linger=yes`. Если нужна настройка, согласуйте её с администратором. Изменения работающих служб применяйте отдельно по [плану обновления](releases.md).

## Сколько стоит наблюдение

```bash
systemctl --user show watch-dog.service watch-dog-metrics.service -p Id -p ActiveState -p InvocationID -p MainPID -p CPUUsageNSec -p MemoryCurrent -p IOWriteBytes -p ControlGroup
```

Снимите показания ещё раз, например через пять минут. Для каждой работающей службы сравните `InvocationID` и `MainPID`. При смене процесса, неизвестных или убывающих счётчиках начните новое окно.

- Загрузка одного ядра в процентах равна `100 × ΔCPUUsageNSec / (секунды × 10⁹)`. `MemoryCurrent` показывает текущее потребление в байтах.
- `[not set]` у `IOWriteBytes` означает, что показатель недоступен. Если разрешено чтение cgroup v2, откройте `/sys/fs/cgroup<ControlGroup>/io.stat`, подставив значение `ControlGroup` вместе с начальным `/`. Сравните `wbytes` одного устройства за тот же период. При наличии нескольких уровней хранения не складывайте их механически. Это запись, учтённая за группой. По ней нельзя вычислить износ флеш-памяти.
- Для истории по службам есть [отдельный пример Processes](../examples/watch-dog-self-linux.md). Он необязателен. Для пользовательских служб проверьте фактическое сопоставление процессов и cgroup.

В примерах `Nice` и `CPUWeight` меняют приоритет. Жёсткая квота [CPUQuota=20%](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html) ограничивает службу пятой частью одного ядра и может увеличить время выполнения проверок. Сравнивайте задержки при одинаковых ограничениях. Время встроенной пробы и накладные расходы можно разделить через [once --timing](configuration.md#core--проверки-сервисов) на отдельном журнале.

## Когда нужен MySQL

В [примере Core с MySQL](../examples/small-vps/mysql.toml) проверка `SELECT 1` по умолчанию выключена. Этот пример использует отдельный `project_id=small-vps-mysql` и другую базу. Если история Core уже ведётся, добавьте в свой TOML только блок `[[checks]]` с `id = "mysql"`. Сохраните прежние `project_id` и путь к базе.

1. В отдельном окружении подготовьте нужные дополнения вместе, например `uv sync --locked --no-dev --extra metrics --extra mysql`. Для проверки учебного файла выполните `uv run --no-sync -m watch_dog config-check --config examples/small-vps/mysql.toml --json`. При работе со своей копией подставьте её путь.
2. Укажите свои `host`, `port`, `user` и `database`. Для пароля используйте `WATCHDOG_MYSQL_PASSWORD` через окружение. В пользовательском unit Core предусмотрен файл `~/.config/watch-dog/secrets.env`. [Образец](../examples/small-vps/secrets.env.example) содержит только имя переменной. На Linux ограничьте каталог режимом `700`, файл режимом `600`. При ручном запуске переменная должна быть доступна этому процессу отдельно.
3. Задайте `enabled = true` в своей копии, проверьте её и выполните `once` на отдельной учебной базе. Убедитесь, что в `status` появилась свежая строка `mysql`. После переключения службы читайте тот же TOML, что указан в её `ExecStart`.
