# Практикум WatchDog

Начните с [одного прохода Core](../README.md#первое-наблюдение). Дальше можно выбрать любой сценарий. Команды рассчитаны на PowerShell и обычный Linux-терминал в корне клона.

Для практикума один раз установите зависимости редактора, Visual и обоих сборщиков. Дополнение `metrics` включает `psutil`, который используется также в Processes.

```bash
uv sync --locked --no-dev --extra metrics --extra visual --extra config-editor
```

Во всех окнах используйте `uv run --no-sync`, чтобы они работали с [одним подготовленным окружением](https://docs.astral.sh/uv/concepts/projects/sync/). Простая проверка диска из README обходится без этих дополнений.

## Увидеть отказ и восстановление

[Проверка ready-file](../examples/watch-dog-file.toml) ждёт появления обычного файла. На чистом клоне первый проход запишет `fail / file_missing`. Каталог `data/watch-dog-file` появляется после этого `once`. Затем создайте файл и повторите проверку.

```bash
uv run --no-sync -m watch_dog once --config examples/watch-dog-file.toml
uv run --no-sync python -c "from pathlib import Path; Path('data/watch-dog-file/ready.flag').touch()"
uv run --no-sync -m watch_dog once --config examples/watch-dog-file.toml
uv run --no-sync -m watch_dog status --config examples/watch-dog-file.toml
uv run --no-sync -m watch_dog history --config examples/watch-dog-file.toml --check ready-file --limit 2 --json
```

В `status` появится `fresh / ok / file_present`. В `intervals` сначала идёт `ok`, следом прежний `fail`. Одинаковые результаты могут объединяться в интервал с `samples_count`. При повторном прохождении флаг уже есть. Чтобы снова увидеть сбой, временно переименуйте только `data/watch-dog-file/ready.flag`.

## Свой сайт и редактор

Сохраните этот TOML как `watch-dog.toml` в корне клона, если там ещё нет своего конфига. Укажите адрес своего приложения. Без запущенного сервиса на порту 8000 проверка, скорее всего, покажет `fail`.

```toml
project_id = "my-site"
journal_path = "data/my-site/checks.sqlite3"
interval_seconds = 30
timeout_seconds = 5

[[checks]]
id = "homepage"
kind = "http"
url = "http://127.0.0.1:8000/"
warn_after_ms = 2000
```

```bash
uv run --no-sync -m watch_dog config-edit core --config watch-dog.toml
uv run --no-sync -m watch_dog config-check --config watch-dog.toml
uv run --no-sync -m watch_dog once --config watch-dog.toml
uv run --no-sync -m watch_dog status --config watch-dog.toml
```

В редакторе откройте `[http]  homepage` и поле `url` клавишей `Enter`. Ещё раз `Enter` применит ввод в памяти, `Esc` отменит ввод. `L` переключает язык подсказок. `s` показывает изменения, `y` записывает их, `n` возвращает в редактор. `q` закрывает его, при несохранённых изменениях потребуется подтверждение. Для других модулей укажите `metrics` или `processes` вместо `core` и путь к своей копии TOML.

В списке источников Metrics и Processes метка `off` означает, что опрос отключён. Если в TOML нет секции, редактор показывает её настройки с пометкой `(default)`. Например, без секции `[docker]` опрос Docker включён. Чтобы отключить его, выберите строку `docker`, нажмите `Enter` и подтвердите `Add docker`. Откройте `enabled`, выберите `no` и нажмите `Enter`. Вернитесь клавишей `Esc` и сохраните изменения. Удаление секции снова включит опрос Docker.

Для постоянного наблюдения замените `once` на `run`. После правок перезапустите соответствующий сборщик. Сохранение файла в редакторе само по себе настройки работающей службы не меняет.

## Возраст внешнего результата

Например, приложение раз в минуту обновляет файл со своим состоянием. Даже при успешном чтении этого файла само наблюдение может оказаться старым. Для опыта возьмите [готовую проверку](../examples/watch-dog-age.toml). Команды создают только учебный журнал и новый файл в `data/watch-dog-age`. Если файл уже есть, команда с режимом `x` остановится без перезаписи.

```bash
uv run --no-sync python -c "import json,time,pathlib; p=pathlib.Path('data/watch-dog-age/status.json'); p.parent.mkdir(parents=True,exist_ok=True); f=p.open('x',encoding='utf-8'); json.dump(dict(status='ok',observed_at=time.time()),f); f.close()"
uv run --no-sync -m watch_dog once --config examples/watch-dog-age.toml
uv run --no-sync -m watch_dog status --config examples/watch-dog-age.toml --json
uv run --no-sync -m watch_dog status --config examples/watch-dog-age.toml --compact
```

Сразу после запуска ожидайте `fresh` и `ok`. Сравните время источника `observed_at` со временем приёма `collected_at` в полном JSON. Через 121 секунду повторите только последнюю команду. Компактный снимок покажет `stale` и `status=null`. Срок внешнего наблюдения (`max_age_seconds = 120`) уже истёк. Для самого опроса Core действует более длинный порог `gap_seconds = 300`. Теперь снова запустите `once` с тем же файлом. Получится `fail / result_stale`. Это свежая проверка, которая обнаружила старые данные.

В Visual у проверки с отметкой источника нажмите `Enter`. В деталях видно время наблюдения и время приёма в UTC. Колонка `age` в общем списке отсчитывается от последнего опроса Core. Если источник устарел, прошлый `ok` остаётся в истории и перестаёт подсвечиваться зелёным в текущей строке.

Порог `max_age_seconds` задают внутри проверки `command`. Откройте `uv run --no-sync -m watch_dog config-edit core --config examples/watch-dog-age.toml`, выберите `external-status` и посмотрите поле. В новом конфиге добавьте проверку `command` клавишей `a`. Пример вызывает `python` из окружения uv. Для запуска из службы задайте в `argv` полный путь к интерпретатору на этом хосте. Смотрите [контракт адаптера](contracts/adapter-v1.md) и [пример публикации JSON](integrations/admin-panel.md).

## Подсчёт проб по часам

Если важно точно посчитать число записанных проб в каждом часе UTC, включите `split_utc_hour = true` в начале TOML Core, до первой секции. В редакторе это поле в блоке `General`. Новые интервалы начнут делиться на границе часа. К уже записанным интервалам правило задним числом не применяется. Час без проб и час с неразделимым интервалом выглядят по-разному. Для графика берите сразу [ряд часов](contracts/reader-v1.md#почасовые-суммы-проб-экспериментально). По умолчанию разбиение выключено, чтобы при длительном стабильном состоянии в журнале было меньше строк.

## Три базы в одном Visual

Эти примеры читают показатели текущего компьютера и список процессов. [Metrics](../examples/metrics-live.toml) собирает частые показания для короткой пробы. [Processes](../examples/processes-live.toml) раз в минуту опрашивает список процессов без Docker и правил служб. Оба конфига задают хранение на 15 минут. На компьютере без доступа к SMART отдельные показатели диска могут быть недоступны. Для длительного мониторинга выберите [обычные настройки хранения](configuration.md).

Проверьте оба файла. Ответ содержит полный `storage_path`. Команды не открывают SQLite и не запускают опрос.

```bash
uv run --no-sync -m watch_dog config-check metrics --config examples/metrics-live.toml --json
uv run --no-sync -m watch_dog config-check processes --config examples/processes-live.toml --json
```

Запустите **по одной команде в отдельном терминале**. Если интересуют только метрики, пропустите Processes и уберите `--processes` вместе с его путём. Для Core достаточно уже выполненного `once`. Первая строка нужна, чтобы наблюдения обновлялись.

```bash
uv run --no-sync -m watch_dog run --config examples/watch-dog.toml
uv run --no-sync -m watch_dog.metrics run --config examples/metrics-live.toml
uv run --no-sync -m watch_dog.processes run --config examples/processes-live.toml
```

В свободном терминале откройте просмотр. `--config` принимает TOML Core, а `--metrics` и `--processes` принимают **файлы SQLite**.

```bash
uv run --no-sync -m watch_dog visual --config examples/watch-dog.toml --metrics data/metrics-live/metrics.sqlite3 --processes data/processes-live/processes.sqlite3
```

| Экран | Что попробовать |
|---|---|
| Core | `↑` и `↓` выбирают проверку, `←` и `→` прокручивают столбцы, `Enter` открывает историю. Время местное. |
| `m` из Core | Выберите CPU. `stale` предупреждает о старой точке, `last` показывает время последней записи. `+` и `-` меняют масштаб, `←` и `→` сдвигают время. Часы в UTC. |
| `p` из Core | Нажмите `f` и введите начало имени. Регистр не важен. Например, `обр` найдёт `Обработчик`, а `работ` его пропустит. `Enter` закрепит фильтр, ещё один `Enter` откроет подробности. Время местное. Список процессов сам по себе не даёт графиков ресурсов каждой программы. Для них нужны [правила слежения](configuration.md#processes--службы-процессы-и-контейнеры). |

`Esc` возвращает назад. `q` закрывает только Visual. Завершите каждый запущенный сборщик через `Ctrl+C` в его окне.

## Лёгкий профиль для Windows

На рабочем ПК можно обойтись без прав администратора и без списка программ. В [metrics-minimal.toml](../examples/metrics-minimal.toml) включены общий CPU и память раз в 30 секунд, а также том `C:\` раз в пять минут. История Metrics хранится 30 дней. Для другого локального тома замените букву в `include = ['C:\']`. Остальные группы явно выключены. Если удалить секции, многие из этих групп включатся по умолчанию. Этот файл только для Windows.

После установки зависимостей [в начале практикума](#практикум-watchdog) запустите в первом окне проверку профиля и сборщик. `config-check` показывает путь к базе. Доступность тома проверяет сам сборщик.

```powershell
uv run --no-sync -m watch_dog config-check metrics --config examples/metrics-minimal.toml --json
uv run --no-sync -m watch_dog.metrics run --config examples/metrics-minimal.toml
```

Во втором окне откройте Visual и нажмите `m`. Для первого значения CPU дождитесь второго опроса. Для заполнения вкладки Core достаточно [одного прохода](../README.md#первое-наблюдение).

```powershell
uv run --no-sync -m watch_dog visual --config examples/watch-dog.toml --metrics data/metrics-minimal/metrics.sqlite3
```

Чтобы изменить профиль, остановите сборщик через `Ctrl+C`, выполните `uv run --no-sync -m watch_dog config-edit metrics --config examples/metrics-minimal.toml` и повторите команды первого окна. В одну базу пишет только один сборщик. Эти команды не настраивают автозапуск и не запускают Processes.

Если по CPU уже есть история с шагом 30 секунд и вы хотите перейти на 60 секунд, укажите новый `[storage].path`, например `../data/metrics-minimal/metrics-60s.sqlite3`. Передайте этот файл и в `--metrics` при открытии Visual. Старый файл останется доступен для чтения. Команда `config-check` проверяет конфигурацию и зависимости. Совместимость с существующими рядами проверит сборщик при запуске.

## Лёгкий профиль для Linux

На Linux берите отдельный [metrics-minimal-linux.toml](../examples/metrics-minimal-linux.toml). В нём включены общий CPU и память раз в 30 секунд, а также корень `/` раз в пять минут. История Metrics хранится 30 дней. База пишется в `data/metrics-minimal-linux/metrics.sqlite3`. Для другой точки монтирования замените `'/'` в `include`. Остальные группы явно выключены. Если удалить секции, многие из этих групп включатся по умолчанию.

Не подставляйте сюда Windows-файл [metrics-minimal.toml](../examples/metrics-minimal.toml). В нём указан том `C:\`. `config-check` проверяет только текст TOML и наличие `psutil`. Он не открывает том, поэтому команда завершится успешно. Сборщик на Linux не найдёт `C:\` и запишет `missing`.

Эти команды нужны для учебной пробы в обычном окне терминала. Они не запускают рабочие службы и не меняют автозапуск. Рабочий сервис Metrics ставится отдельно по [развёртыванию](deployment.md). Пример слежения за уже работающими службами WatchDog лежит в [watch-dog-self-linux.md](../examples/watch-dog-self-linux.md).

После установки зависимостей [в начале практикума](#практикум-watchdog) запустите в первом окне проверку профиля и сборщик.

```bash
uv run --no-sync -m watch_dog config-check metrics --config examples/metrics-minimal-linux.toml --json
uv run --no-sync -m watch_dog.metrics run --config examples/metrics-minimal-linux.toml
```

В JSON найдите `storage_path`. Путь должен заканчиваться на `data/metrics-minimal-linux/metrics.sqlite3`. Во втором окне откройте Visual и нажмите `m`. Для первого значения CPU дождитесь второго опроса. Для заполнения вкладки Core достаточно [одного прохода](../README.md#первое-наблюдение).

```bash
uv run --no-sync -m watch_dog visual --config examples/watch-dog.toml --metrics data/metrics-minimal-linux/metrics.sqlite3
```

На экране Metrics должны появиться CPU, память и позже свободное место корня `/`. Чтобы изменить профиль, остановите сборщик через `Ctrl+C`, выполните `uv run --no-sync -m watch_dog config-edit metrics --config examples/metrics-minimal-linux.toml` и повторите команды первого окна. Visual закрывается клавишей `q`. В одну базу пишет только один сборщик. Эти команды не запускают Processes.

Если по CPU уже есть история с шагом 30 секунд и вы хотите перейти на 60 секунд, укажите новый `[storage].path`, например `../data/metrics-minimal-linux/metrics-60s.sqlite3`. Передайте этот файл и в `--metrics` при открытии Visual. Старый файл останется доступен для чтения.

После остановки сборщика история останется в `data/metrics-minimal-linux/`. Для повторного запуска с теми же настройками используйте прежнюю команду. Если вам нужна отдельная история, задайте другой путь к базе и откройте его в Visual.

## Если у вас только командная строка

Команды используют окружение из начала практикума. Если вы выполнили только шаги из README, замените в следующих трёх командах `uv run --no-sync` на `uv run --locked --no-dev`.

```bash
uv run --no-sync -m watch_dog config-catalog
uv run --no-sync -m watch_dog status --config examples/watch-dog.toml --json
uv run --no-sync -m watch_dog history --config examples/watch-dog.toml --check disk --limit 5 --json
```

`config-catalog` перечисляет поля, а `config-check` проверяет их значения. В JSON `status` сначала проверьте `journal_state`, затем найдите нужный `check_id` в `checks`. Учитывайте `observation_state` вместе с `last_result.status` и `reason_code`. При отсутствии результата `last_result` может быть `null`. Старое `ok` не подтверждает доступность прямо сейчас.

### Прочитать готовые базы из Python

После запуска трёх сборщиков откройте `uv run --no-sync python` из корня клона. Вставьте этот фрагмент. Он читает сохранённые результаты и не опрашивает службы. У каждого чтения своё время. Если базы Metrics или Processes ещё нет, соответствующий reader завершится ошибкой открытия файла, а не пустым списком.

```python
from watch_dog.config import load_config
from watch_dog.reader import read_snapshot
from watch_dog.metrics.reader import read_latest
from watch_dog.processes.reader import read_census

core = load_config("examples/watch-dog.toml", require_runtime=False)
snapshot = read_snapshot(core)
print(snapshot["journal_state"])
for check in snapshot["checks"]:
    if check["check_id"] == "disk":
        result = check["last_result"] or {}
        print(check["observation_state"], result.get("status"), result.get("reason_code"))

for row in read_latest("data/metrics-live/metrics.sqlite3"):
    if row["metric"] == "cpu.utilization":
        print(row["observed_at"], row["value"], row["unit"], row["reason"])

print(read_census("data/processes-live/processes.sqlite3", limit=1))
```

Последняя команда выводит не более одной строки переписи процессов. Историю присутствия читает `read_presence`. В режиме `scanner` фоновые процессы попадают в `read_census`. Функция `read_latest` из модуля Processes показывает отслеживаемые группы и Docker, поэтому в этом примере её результат может быть пустым. Подробные схемы есть у [Core](contracts/reader-v1.md), [Metrics](contracts/metrics-reader-v1.md) и [Processes](contracts/processes-reader-v1.md).

## Если что-то пошло не так

| Что видно | Что проверить |
|---|---|
| `missing` или `status` завершился с кодом `3` | Запускали ли вы `once` с тем же конфигом, совпадает ли `project_id` и доступен ли журнал. Существующую базу сохраните. |
| `configuration/input error`, код `2` | Прочитайте stderr. Сверьте модуль, путь к TOML и зависимости. Core проверяет возможность записи в каталог журнала временным файлом. |
| Visual открывается без графика | Дождитесь первых показаний. Для графика Metrics нужно хотя бы 19 строк терминала. Сравните путь к базе с `storage_path` и откройте `m` или `p` из основного списка. |
| `not a terminal` | Для интерактивного режима нужен терминал. В скрипте используйте команды JSON выше. |

Пути **внутри** TOML отсчитываются от самого файла, аргументы командной строки — от рабочей папки. Например, `examples/watch-dog-metrics.toml` указывает на `examples/data/watch-dog-metrics.sqlite3`. Если перенести этот же TOML в корень, получится `data/watch-dog-metrics.sqlite3`. Для своего проекта выбирайте отдельный журнал.
