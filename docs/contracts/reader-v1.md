# Read-only contract v1

Ядро WatchDog пишет SQLite; читатели только читают. Reader не зависит от Django и не запускает пробы.

Уточнение назначения от 2026-11-16: данные предназначены для проектов (админка, статистика, машинный анализ), DataSaver и дополнительных процессов самого WatchDog (Visual, аналитика). Сама SQLite является единым интерфейсом: доверенные потребители вправе читать нужные таблицы/views напрямую в read-only режиме. Python-reader необязателен; обязательный шлюз или отдельный API-сервис не требуется. Этот документ описывает схему и семантику, а не принуждает к посреднику. Доступа к соединению writer или памяти ядра у читателей нет. SLI, доли результатов и другие аналитические выводы не вычисляются основным циклом ядра. Visual и аналитика работают отдельными процессами со своим ритмом. Наличие всех будущих читателей здесь не заявляется. См. [границы архитектуры](../architecture.md).

Для согласованного снимка активной базы используйте [команду export](../integrations/export-selection.md). Чтение через reader не создаёт резервную копию. Обычное копирование файла открытой SQLite может пропустить часть данных. [Статус проверки восстановления и Health v1](../integrations/README.md#приёмка)

Каждый потребитель открывает собственное внешнее read-only подключение, включая Visual и аналитические процессы WatchDog. Соединение writer не разделяется с читателями. Для тяжёлого анализа рекомендуется ограниченная выборка в собственную рабочую копию/память вместо длительной транзакции над живой базой. ORM-модель может описывать таблицы для удобства, но должна запрещать запись.

Текущая схема 5 записывает `unknown`, когда проверка не дала достоверного результата, и `fail`, когда исправно выполненная проверка установила отказ, включая сетевой таймаут сервиса. `disabled` — штатное отключение без пробы. Отсутствие строки — отдельная ситуация. Непредвиденный сбой самого измерителя не записывается как отказ сервиса. Старые строки при миграции не переклассифицируются.

```python
from watch_dog.config import load_config
from watch_dog.reader import read_snapshot, read_history

# Читателю не нужны пароли/драйверы исполняемых проверок.
cfg = load_config('/etc/watch-dog/watch-dog.toml', require_runtime=False)
snapshot = read_snapshot(cfg)
history = read_history(cfg.journal_path, check_id='mysql', limit=1000)
```

`read_snapshot(config, now=None)` возвращает `kind=watch_dog.snapshot`, `version=1`, `project_id`, `generated_at`, `journal_state`, `checks`. journal_state: ready/missing/broken/unsupported/identity_mismatch. Каждый check содержит check_id, observation_state, last_result. observation_state: fresh/stale/missing/disabled/clock_invalid. Успешный исторический last_result при stale не означает текущий успех. Срок freshness для проверки без своего `interval_seconds` — `gap_seconds`. Если интервал задан у проверки, порог равен `max(её период, gap_seconds × её период / общий interval_seconds)` и не меньше периода. Время более чем на 300 секунд в будущем — clock_invalid.

`disabled` — штатное отключение в конфиге. Проба не запускается, драйвер и секрет отключённой проверки не требуются. У такого интервала samples_count остаётся 0, а длительности остаются NULL: это не измерение и не нулевая длительность. Повторы в те же UTC-сутки схлопываются по общим правилам. Включение меняет definition и открывает новый интервал уже настоящей пробой. observation_state `disabled` означает свежую записанную строку со status=disabled. Пока такой строки нет, состояние `missing`, даже если в конфиге проверка выключена. Устаревшая строка отключения даёт `stale`, а не вечный disabled.

`unknown` — попытка была, но достоверного результата нет: процесс адаптера не запустился, упал, ответил не по протоколу, превысил вывод или был остановлен по своему сроку до JSON. Это явная строка, не пропуск. Сетевой таймаут, который завершившийся адаптер сам записал как `fail`/`timeout`, остаётся `fail`. Причина `adapter_timeout` отличается от `timeout`. Резервная проверка не запускается. Свежая запись `unknown` не является ни `disabled`, ни отсутствием строки; observation_state считается по возрасту, а вердикт лежит в status.

`read_history(path, check_id=None, since=None, until=None, limit=1000, before_id=None)` возвращает kind=watch_dog.history, version=1, project_id, journal_state, intervals, next_before_id. Missing возвращает structured missing; неподдерживаемая/повреждённая существующая БД вызывает ValueError/sqlite3.Error. Все интервалы пересечения окна выдаются целиком, until exclusive. История содержит legacy и прежние определения; snapshot — только текущий definition_id.

SQLite metadata содержит schema_version и project_id. Читатели принимают версии 1–5. Новая база создаётся версией 5. Более раннюю версию writer при открытии переводит в 5: добавляет недостающие столбцы, разрешает статусы `disabled` и `unknown` и пересоздаёт views. Существующие строки при этом не переписываются: прежний `fail` не становится `unknown`. Само чтение базу не изменяет и не мигрирует. Views `wd_intervals_v1`/`wd_latest_v1` документируют поля:

- id, check_id, definition_id;
- status (`ok`/`warn`/`fail`/`disabled`/`unknown`), reason_code, detail;
- first_checked_at, last_checked_at (aware UTC с Z);
- samples_count, duration_ms (последняя длительность, nullable для legacy и для пробы без измеренной длительности);
- duration_min_ms, duration_max_ms, duration_sum_ms, duration_min_at, duration_max_at;
- max_gap_ms, clock_reversed, schedule_interval_seconds;
- observed_at (nullable UTC с Z): время внешнего наблюдения проверки `command` с `max_age_seconds`. У остальных проб и у старых строк поле NULL.

Писатель схемы 5 добавляет nullable `observed_at`, версию не повышает и старые строки не переписывает. Чтение столбец не создаёт. На прежней схеме наблюдаемое время и view `wd_active_latest_v1` недоступны до открытия новым писателем. Если `observed_at` известен, Python-reader добавляет `collected_at` = `last_checked_at`: это время принятия результата Core, не время источника. Столбца `collected_at` в SQLite нет. Прямой SQL берёт `last_checked_at`.

Для `command` с `max_age_seconds` свежесть сборщика по `last_checked_at` недостаточна. После обычного порога reader дополнительно смотрит успех `ok`/`warn`: нет `observed_at` — `stale`; метка неразборчива, в будущем относительно `generated_at` или позже `collected_at` — `clock_invalid`; возраст `observed_at` больше `max_age_seconds` — `stale`. Равенство порогу ещё `fresh`. Исторический `last_result.status=ok` при таком `stale` не текущий успех. Compact тогда даёт `status=null`. Подтверждённые `fail` и `unknown` остаются `fresh`, пока свежа запись сборщика. Старая схема 5 без столбца даёт NULL: записанный успех такой проверки reader считает `stale`. Прямой SQL повторяет эти сравнения сам; один `status=ok` и свежий `last_checked_at` могут дать ложный текущий успех.

Минимум, максимум и сумма относятся к пробам внутри интервала. При равных экстремумах сохраняется время первого такого наблюдения. Эти поля заполняются у интервалов, записанных схемой, которая их знает. Строки прежней схемы после миграции сохраняют прежние samples_count и duration_ms; новые столбцы остаются NULL. NULL не заменяется последней длительностью, нулём или произведением длительности на число проб. Среднее в таблице не хранится. Python-reader добавляет duration_avg_ms = duration_sum_ms / samples_count, когда сумма известна и samples_count > 0; иначе duration_avg_ms равен null. Прямой SQL-читатель считает среднее сам по тем же правилам.

max_gap_ms — наибольший наблюдённый неотрицательный промежуток между соседними сохранёнными отметками одной проверки, включая промежуток от предыдущей отметки, из-за которого открыт этот интервал. Единица — миллисекунды. Первая отметка проверки не имеет предыдущей: max_gap_ms и clock_reversed остаются NULL, это не ноль. schedule_interval_seconds при этом записывается: это фактический период проверки, общий `interval_seconds`, если своего поля нет, иначе период из `[[checks]]`. Промежуток больше порога свежести этой проверки открывает новый интервал и сохраняется в его max_gap_ms, поэтому разрыв не исчезает. Пока интервал состоит из одной новой пробы, следующий merge начинает отсчёт; если в старой строке уже больше одной пробы, а max_gap_ms неизвестен, дальнейшие merge не подменяют его новым частичным максимумом.

Отрицательный шаг часов открывает новый интервал: clock_reversed=1, max_gap_ms остаётся NULL. Модуль шага не записывается как задержка. Положительный шаг, длинная пауза, рестарт процесса и скачок часов вперёд имеют одну и ту же форму записи. Ядро не называет их задержкой планировщика. schedule_interval_seconds фиксируется при создании интервала и не переписывается сменой конфига; смена периода меняет definition и открывает новый интервал. Python-reader добавляет gap_deviation = (max_gap_ms / 1000 - schedule_interval_seconds) / schedule_interval_seconds, когда оба значения известны и период больше нуля. Иначе null. Доли 5%, 20%, 50% и 100% не являются порогами и в базу не записываются. Прямой SQL-читатель считает отклонение сам.

`wd_latest_v1` выбирает последнюю записанную строку по `check_id`/`definition_id`. Этот view не выбирает текущую конфигурацию и не вычисляет freshness. После смены определения у проверки в нём остаются строки и прежнего, и нового `definition_id`. Писатель публикует текущий набор в таблице `active_checks` (`check_id`, `definition_id`, `after_id`). View `wd_active_latest_v1` возвращает последнюю строку опубликованного определения с `id > after_id`. Reader считает freshness явно; обновление конфигурации не должно показывать чужую старую пробу как текущую.

Для [панели](../integrations/admin-panel.md) используйте компактный снимок и контролируйте `generated_at`. Если нужна диагностика через Django без установки reader, добавьте в настройки отдельное подключение только для чтения.

```python
DATABASES['watchdog_log'] = {
    'ENGINE': 'django.db.backends.sqlite3',
    'NAME': 'file:/var/lib/watch-dog/history.sqlite3?mode=ro',
    'OPTIONS': {'uri': True},
}
```

В приложении подставьте ожидаемые `check_id` и `definition_id` из проверенного конфига. Оба значения передавайте параметрами. Пример рассчитан на журнал после запуска нового Core.

```python
from django.db import connections
with connections['watchdog_log'].cursor() as cursor:
    cursor.execute(
        'SELECT check_id, definition_id, status, reason_code, last_checked_at, observed_at '
        'FROM wd_active_latest_v1 WHERE check_id = %s AND definition_id = %s',
        [expected_check, expected_definition],
    )
    row = cursor.fetchone()
```

При прямом SQL приложение проверяет версию схемы, `project_id`, обе метки времени и допустимый возраст. Отсутствие строки означает, что подтверждённой пробы этой пары нет. Подстановка произвольной старой строки из `wd_latest_v1` может скрыть смену настроек. Web-запрос не должен создавать журнал.

Права фактических пользователей на SQLite/WAL нужно проверить при Linux-внедрении. Не давать всему серверу write-доступ к state-dir. CLI status/history используют режим reader без проверки секретов/драйверов; config-check/once/run проверяют runtime-зависимости.

## Диагностика процесса Core

`status --diagnostics --json` добавляет к полному снимку ключ `diagnostics` со [схемой самодиагностики](../diagnostics.md). У штатного `status --json`, `status --compact` и `read_snapshot` набор полей прежний. Ключ доступен только при явном запросе и несовместим с `--compact`. Состояние публикации сборщика и свежесть конкретной проверки оцениваются отдельно.

## Клиент панели

[Пример с компактным JSON, публикацией файла и обработкой ошибок](../integrations/admin-panel.md).

Панели нужен один текущий результат на проверку из загруженной конфигурации: compact и возраст опубликованного файла. Откройте TOML через `load_config(path, require_runtime=False)` и вызовите `read_snapshot(config)` либо `python -m watch_dog status --config PATH --json`. Команда `python -m watch_dog status --config PATH --compact` выдаёт [сокращённый JSON для панели](../integrations/admin-panel.md). Секреты runtime читателю не нужны.

Если у Core 11 проверок и у каждой сменилось определение, в `wd_latest_v1` остаётся 22 строки: прежняя и новая пара `check_id` + `definition_id`. Это история определений. Число строк этого view не равно числу проверок панели. Текущий набор после записи результата содержит не больше одной строки на активный `check_id`.

`wd_active_latest_v1` строится только от опубликованного `active_checks` и только от строк текущего срока (`id > after_id`). В набор входят и явно выключенные проверки: после записи `status=disabled` такая строка видна в view. Пока новой строки текущего срока нет, проверки в view нет, даже если в `wd_latest_v1` ещё лежит прежний успех того же `check_id`. Снятый из TOML `check_id` исчезает из `active_checks`; его интервалы остаются в журнале.

Пустую таблицу до первой публикации может создать импорт истории. Сборщик помечает публикацию ключом `active_registry` в `metadata`, даже если в конфиге нет проверок. Пустой набор после такой публикации скрывает прошлые результаты. Пока маркер и строки отсутствуют, действует чтение старой схемы. Если у опубликованного набора пропал защитный триггер, читатель перестаёт подтверждать актуальность старых результатов. Следующий писатель восстанавливает триггер и ждёт новые пробы.

Перед прямым SQL проверьте поддержку набора:

```sql
SELECT name FROM sqlite_master
 WHERE name IN ('active_checks', 'wd_active_latest_v1');
PRAGMA table_info(active_checks);
```

Нужны оба объекта и столбец `after_id`. Нет объектов — база ещё не открывалась писателем с публикацией набора либо это схема без этих объектов. Отсутствие view само по себе не делает журнал `broken`. Для такой базы используйте `read_snapshot(config)`. Совпадения `definition_id` самого по себе недостаточно, если конфигурацию уже меняли и вернули обратно. Чтение объекты не создаёт и схему не мигрирует.

Сначала смотрите `journal_state`: `ready`, `missing`, `broken`, `unsupported`, `identity_mismatch`. При значении кроме `ready` текущих результатов нет: у проверок `observation_state=missing` и `last_result=null`. Нет файла — `missing`, файл не создаётся. Чужая `project_id` — `identity_mismatch`. Неизвестная `schema_version` — `unsupported`. Повреждённая база — `broken`.

Текущую строку нельзя выбирать как `MAX(last_checked_at)`, `ORDER BY last_checked_at DESC` или любым другим максимумом времени. Отставшая запись прежнего определения может получить более позднюю метку. Смена конфигурации историю не удаляет: `read_history` и `wd_intervals_v1` по-прежнему отдают прежние определения.

Свежесть на панели — это `observation_state` вместе с `last_result.status`. `fresh` и `ok` — текущий успех. `stale` сохраняет исторический `last_result`, но это не текущий успех. `missing` — нет строки текущего срока. `disabled` — свежая явная запись отключения. `clock_invalid` — метка больше чем на 300 секунд в будущем либо неразборчива. Возраст сборщика считайте от `generated_at` к `last_checked_at`. Порог тот же, что у `read_snapshot` выше. У `command` с `max_age_seconds` дополнительно действует возраст `observed_at`, как описано выше: свежий `last_checked_at` и `status=ok` сами по себе доступность не подтверждают. `status=ok` при `stale` не означает доступность сейчас.

`read_snapshot` принимает загруженный `config`, а не один путь к SQLite. Из конфигурации берутся `project_id`, `journal_path`, текущие `check_id`/`definition_id` и порог свежести. В `checks` только проверки этого TOML, в его порядке.

Читатели принимают схемы 1–5. Старая база может не содержать `active_checks` и `wd_active_latest_v1`; `read_snapshot` тогда сопоставляет текущий `definition_id` и не мигрирует файл. После публикации набора с `after_id` повтор A→B→A не делает прежний успех A текущим: в пределах уже записанных данных `read_snapshot` может вернуть исторический `last_result` определения A с `observation_state=stale`, а в `wd_active_latest_v1` этой проверки нет, пока нет новой пробы с `id > after_id`. Если B открыли без единой пробы, возврат к A ведёт себя так же. До публикации `after_id` читатель сверяет и более поздние строки этого `check_id`. Если после A записана другая версия B, старый A не станет текущим. Переключение без единой записи в старой базе восстановить нельзя. Когда набор уже опубликован, триггер `wd_active_foreign_row` исключает прежнюю пробу после вставки другой версии старым писателем. Исторический импорт с префиксом `legacy:` набор не переключает.

Пока писатель не открыл восстановленный TOML, в `active_checks` остаётся предыдущий набор. Панель с новым конфигом опирается на `read_snapshot(config)`: совпавший исторический результат не становится `fresh`, если опубликованное определение другое или строка вне текущего срока. Прямой SQL по `wd_active_latest_v1` в этот момент отражает опубликованный набор писателя. Запись прежнего определения с более поздним `last_checked_at` не попадает в view текущего набора.

Нет строки текущего определения и срока — `observation_state=missing`, `last_result=null`. Это не `fail` и не `disabled`. Так бывает до первой пробы, сразу после смены определения и у новой проверки.

`status --json` печатает тот же снимок, что `read_snapshot`. `status --compact` оставляет идентификаторы проверки и определения, состояние наблюдения, статус и время последнего результата. Для отсутствующей, просроченной или недостоверной точки `status` равен `null`. Согласованная копия SQLite — команда `export`; в `snapshot.sqlite` сохраняются views журнала, включая `wd_active_latest_v1`, если они уже были. Копия свежесть не оценивает. Для панели не копируйте открытый файл SQLite обычным копированием.

## Почасовые суммы проб (экспериментально)

Для графика за несколько дней вызывайте `read_hour_series` один раз на всё окно. Цикл из сотен вызовов `read_hour_counts` повторяет подготовку и чтение. Час относится к времени записи пробы Core, а `observed_at` внешнего источника в этом разбиении не участвует.

Это экспериментальное чтение уже записанных `samples_count`. Функции не измеряют длительность часа, не считают покрытие слотов и не восстанавливают время внутри старого интервала. `precision=exact` значит только то, что сумму проб этого часа UTC можно взять из журнала без догадки. Пустой час даёт `groups=[]`, а не доказательство, что сервис работал все 3600 секунд. Поля `duration_*` сюда не входят.

Чтобы новые строки не пересекали час UTC, включите в Core `split_utc_hour = true`. Старые журналы и импорт сами не режутся: интервал через границу часа даёт `precision=unknown` и `groups=null`, исходные `samples_count` в `read_history` сохраняются. После смены определения читайте текущий `definition_id`; без фильтра чужой старый интервал того же `check_id` может сделать час неизвестным. Передайте `project_id` своего проекта: чужая база вернёт `journal_state=identity_mismatch`. Окно `read_hour_series` — от 1 до 337 часов UTC, полуинтервал `[since, until)`. Слишком длинное окно, наивное время и невыровненный час отклоняются. Нет файла — `journal_missing`. Повреждённая метка, неизвестная зона, обратный интервал и нулевая календарная дата не дают выдуманных сумм.

```python
from datetime import datetime, timedelta, timezone
from watch_dog.config import load_config
from watch_dog.reader import read_hour_counts, read_hour_series

cfg = load_config('/etc/watch-dog/watch-dog.toml', require_runtime=False)
hour = datetime(2026, 11, 12, 11, tzinfo=timezone.utc)
counts = read_hour_counts(
    cfg.journal_path, hour,
    check_id=cfg.checks[0].id,
    definition_id=cfg.checks[0].definition_id,
    project_id=cfg.project_id,
)
if counts['journal_state'] != 'ready' or counts['precision'] != 'exact':
    print(counts['journal_state'], counts['reason'])
else:
    print(counts['groups'])  # суммы проб, не длительность часа

series = read_hour_series(
    cfg.journal_path, hour, hour + timedelta(hours=24),
    check_id=cfg.checks[0].id,
    definition_id=cfg.checks[0].definition_id,
    project_id=cfg.project_id,
)
if series['journal_state'] == 'ready':
    for bucket in series['hours']:
        if bucket['precision'] == 'exact':
            print(bucket['hour_start'], bucket['groups'])
        else:
            print(bucket['hour_start'], 'unknown')
```
