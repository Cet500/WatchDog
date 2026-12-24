# Processes reader v1

Отдельная SQLite сборщика процессов, служб и контейнеров. Это не журнал сервисных проверок и не база метрик хоста. У файла свой признак `product_id=watch-dog-processes` и `schema_version=1`. Чужой файл на запись не открывается.

Читатель открывает файл сам, в режиме read-only, и не получает соединение писателя. Представления можно читать напрямую. Visual читает их так же: `python -m watch_dog visual --processes PATH`, затем клавиша `p`. Без `--processes` экран сообщает, что база не задана, и файл не создаёт. История ограничивается объектом, временем и числом строк: `limit` от 1 до 10000. Для событий и снимков окно `[start, end)` включает точку на нижней границе и исключает верхнюю. Для замеров возвращается интервал, который пересекает `[start, end)`. Если заданы обе границы и `start >= end`, строк нет.

Времена в представлениях — UTC. `observed_unix`, `slot_start` и `slot_end` — целые секунды. `slot_start` и `slot_end` — слот расписания, в котором строка опубликована. Промежуток CPU задают `cpu_from`/`cpu_to`. У каждого направления ввода-вывода свой промежуток: `read_from`/`read_to`, `write_from`/`write_to`, `rx_from`/`rx_to`, `tx_from`/`tx_to`. Это время предыдущего сопоставимого отсчёта этого направления и время текущего. Пропуск одного направления не сдвигает базу другого. `disk_from`/`disk_to` и `net_from`/`net_to` заполнены только когда оба направления пары измерены на одном промежутке; иначе эти общие поля пустые. `cpu_percent` — проценты одного ядра: 100 означает, что процесс занял одно ядро целиком; на нескольких ядрах значение может быть больше 100. Память и объёмы ввода-вывода — байты. Объём относится к своему промежутку, а не к номинальному периоду и не к слоту расписания. Пропущенный опрос не становится нулевой дельтой и не сужает окно до одного периода. Если предыдущего отсчёта этого направления нет или у суммы участников разные окна, поле — `gap` и его границы пустые. `null` вместе с состоянием `gap` или `unavailable` — это пропуск, а не ноль. Состояние `ok` и значение 0 — измеренный ноль.

```sql
-- URI SQLite: file:/path/processes.sqlite3?mode=ro
PRAGMA query_only=ON;

SELECT subject_kind, subject_id, identity_key, rule_id, name, runtime_state, pid, started_at,
       observed, last_seen_at, sample_slot, cpu_percent, cpu_state, memory_bytes, memory_state,
       read_bytes, read_state, write_bytes, write_state, rx_bytes, rx_state, tx_bytes, tx_state, coverage
FROM processes_latest_v1
ORDER BY subject_kind, subject_id;

SELECT event_id, observed_at, observed_unix, event_type, subject_kind, subject_id,
       identity_key, name, pid, started_at
FROM processes_events_v1
WHERE (:start IS NULL OR observed_unix >= :start)
  AND (:end IS NULL OR observed_unix < :end)
ORDER BY observed_unix, event_id
LIMIT 1000;

SELECT subject_kind, subject_id, identity_key, slot_start, slot_end, slot_start_utc, slot_end_utc,
       cpu_percent, cpu_state, cpu_from, cpu_to, memory_bytes, memory_state,
       read_bytes, read_state, read_from, read_to, write_bytes, write_state, write_from, write_to,
       disk_from, disk_to,
       rx_bytes, rx_state, rx_from, rx_to, tx_bytes, tx_state, tx_from, tx_to,
       net_from, net_to, coverage
FROM processes_samples_v1
WHERE (:start IS NULL OR slot_end > :start)
  AND (:end IS NULL OR slot_start < :end)
ORDER BY subject_kind, subject_id, slot_start
LIMIT 1000;

SELECT snapshot_id, slot_start, observed_at, observed_unix, source_state,
       instance_id, identity_key, name, pid, started_at
FROM processes_census_v1
ORDER BY slot_start, instance_id
LIMIT 1000;

SELECT source, slot_start, observed_at, observed_unix, state, detail
FROM processes_sources_v1
ORDER BY source, slot_start;

SELECT instance_id, identity_key, name, pid, started_at, observed_at, observed_unix
FROM processes_presence_v1
ORDER BY pid, identity_key;

SELECT id, started_at, started_unix, ended_at, ended_unix, reason
FROM processes_gaps_v1
ORDER BY started_unix, id;

SELECT subject_kind, subject_id, identity_key, rule_id, name, slot_start, slot_end,
       state, detail, inode, control_group
FROM processes_cgroup_io_status_v1
ORDER BY subject_kind, subject_id, slot_start
LIMIT 1000;

SELECT subject_kind, subject_id, identity_key, slot_start, slot_end, device, inode,
       rbytes, rbytes_state, rbytes_from, rbytes_to,
       wbytes, wbytes_state, wbytes_from, wbytes_to,
       rios, rios_state, rios_from, rios_to,
       wios, wios_state, wios_from, wios_to
FROM processes_cgroup_io_v1
ORDER BY subject_kind, subject_id, slot_start, device
LIMIT 1000;
```

```python
from watch_dog.processes.reader import (
    read_census, read_cgroup_io, read_cgroup_io_status, read_events, read_gaps,
    read_latest, read_presence, read_samples, read_sources,
)

latest = read_latest('/var/lib/watch-dog/processes.sqlite3')
events = read_events('/var/lib/watch-dog/processes.sqlite3', subject_kind='process', start=1_700_000_000, end=1_700_086_400)
samples = read_samples('/var/lib/watch-dog/processes.sqlite3', subject_kind='group', subject_id=4, limit=1000)
```

## Что лежит в latest

`processes_latest_v1` показывает группы правил, автоматический объект движка Docker и контейнеры. Фоновые процессы туда не входят: они видны в снимке. `subject_kind` — `group`, `engine` или `container`.

`runtime_state` для работающей группы — `running`. После подтверждённого завершения поколения — `absent`. Если правило выключили в конфигурации, состояние `untracked`: это не событие исчезновения, новые замеры не пишутся. У контейнера `running`, `exited` или `absent`. Остановленный и удалённый контейнер в latest не показывает прежний CPU и память как текущие: значения пустые, состояния `unavailable`. Сами прошлые замеры остаются в `processes_samples_v1`.

Пока группа не `running`, последнее число не выдаётся за текущее потребление.

## Экземпляры, события и группы

Экземпляр процесса внутри базы — это PID и время старта в микросекундах на хосте из `host_id`. Повторно выданный PID с другим временем старта — новый экземпляр. Тот же PID и то же время старта после перезапуска сборщика сохраняют прежний id.

События — первое `discovered` и первое подтверждённое `absent`. Время события — время опроса, который это увидел, а не оценка момента между опросами и не порядок записи. Поздний опрос с более ранним временем не стирает более позднее присутствие и не отодвигает уже подтверждённое отсутствие вперёд. Исчезновение пишется только после полного успешного перечисления. Частичный опрос и недоступный источник обновляют `processes_sources_v1` и не создают ложных исчезновений. Пропущенные слоты остаются пустыми.

Группа и её запуск различаются. На Linux ключ запуска содержит unit и `InvocationID` действующего запуска. Этот идентификатор различает два входа в `active` в одну и ту же секунду; текстовый `ActiveEnterTimestamp` имеет разрешение в секунду и сам по себе ключом не является. Отметка учитывается, пока `ActiveState` равен `active` или `reloading` и `InvocationID` есть. Остановленная служба — подтверждённое отсутствие текущего запуска, даже если историческая отметка непустая. `active` без идентификатора и неразборчивый ответ systemd — недоступный опрос, а не остановка. Смена воркера оставляет тот же ключ, новый вход службы открывает другой запуск. На Windows ключ — корневой процесс независимого запуска, отобранный по абсолютному пути. В группу входят только потомки с подтверждённым `ppid`: родитель есть в этом опросе и на каждом ребре стартовал не позже потомка. Повторно выданный PID более нового родителя старого воркера не усыновляет. Две копии одного файла получают два запуска. Правило Nginx — обычное правило `id = "nginx"`; в примере оно выключено.

Потоки не имеют собственных экземпляров. Их время уже входит в CPU процесса.

Память группы — сумма RSS подтверждённых участников. Общие страницы могут быть посчитаны в каждом участнике; это не PSS. Если состав неполон или у части участников нет памяти, `memory_state = partial`, а значение — сумма известных, не ноль. Совсем без данных — `unavailable` и пустое значение.

## Ввод-вывод

Для процессов хоста сеть не собирается: `rx_state` и `tx_state` равны `unavailable`. Надёжного источника, который относит байты к одному процессу, у сборщика нет.

Диск процесса пишется только из подтверждённых счётчиков хранилища. На Linux это `read_bytes` и `write_bytes`. На Windows стандартные счётчики ввода-вывода сюда не подставляются, поэтому дисковые поля остаются `unavailable`. Первый отсчёт, уменьшение счётчика и смена экземпляра дают `gap`. Совпадение двух отсчётов даёт 0 и состояние `ok`. Эти поля не заменяются суммой cgroup `io.stat`.

При явном `[cgroup_io] enabled = true` сборщик дополнительно читает cgroup v2 `io.stat` только у однозначной systemd-группы: Linux, ключ запуска с `systemd`, подтверждённый `ControlGroup` службы либо единственный путь cgroup участников, и этот путь не делят две текущие группы. Подтверждённый `ControlGroup` текущего запуска остаётся основанием для чтения, даже если cgroup чужого процесса не прочитана или `MainPID` не подтверждён: эти дыры делают состав группы неполным и не отменяют путь службы. Без `ControlGroup` путь выводится только при полном чтении cgroup и успешном опросе служб. Windows-группы, дерево `dockerd` без `docker.service` и неоднозначный путь строк не получают. Схема чтения остаётся `schema_version=1`. Прежние представления и столбцы не меняются. База, записанная до этих представлений, при чтении даёт пустой список, пока её не откроет новый сборщик: он создаёт таблицы и не переписывает уже лежащие замеры.

`processes_cgroup_io_status_v1` хранит один статус на группу и слот: `ok`, `unavailable`, `permission_denied`, `unsupported` или `source_error`. `permission_denied` — отказ в доступе, не ноль. `inode` — inode каталога cgroup на этом опросе. Повторная запись того же слота не создаёт вторую строку.

`processes_cgroup_io_v1` хранит дельты `rbytes`, `wbytes`, `rios` и `wios` отдельно по устройству `major:minor`. Раздел и родительский диск не складываются. Первый отсчёт устройства, уменьшение счётчика и смена inode дают `gap`. Inode сверяется с базой этого устройства, а не с первой строкой группы: устройство, которого не было в промежуточном чтении, после новой cgroup не продолжает старое поколение. Совпадение двух отсчётов даёт 0 и `ok`. Отсутствующее поле в строке `io.stat` — `unavailable`. Пустой успешный `io.stat` не пишет строки устройств. Пропуск чтения не сдвигает базу направления и не становится нулевой дельтой. Счётчик вне диапазона SQLite INTEGER не записывается и не роняет публикацию. Сумма устройств в представление не пишется.

У контейнера CPU, память, сумма чтения и записи и сумма RX/TX берутся из Docker stats, когда поле есть. Имя дисковой операции сравнивается без учёта регистра: `read`/`write` и `Read`/`Write` — одни и те же направления. Отсутствующее поле, отсутствующее направление интерфейса, отсутствующий тип дисковой операции и строка, в которой направление названо, а значение повреждено, — `unavailable`, не ноль и не сумма только целых строк. Явный 0, пустой объект `networks` и пустой список дисковых операций — измеренный ноль. Первый отсчёт счётчика — `gap`.

`coverage = complete`, когда состав полон и ни одна применимая метрика не является частичной суммой. `partial` — неполный состав или частичная сумма. `unavailable` — ни одна применимая метрика не получена. Для процесса хоста неприменимая сеть не делает охват частичным. Для контейнера сеть и диск ожидаются: их отсутствие видно в состоянии поля.

## Снимки и источники

`processes_census_v1` — исторические снимки фонового присутствия режима `scanner`. Пустой успешный снимок возвращает одну строку с пустым `instance_id`. `source_state` — `ok` или `partial`. Процесс, который успел начаться и завершиться между снимками, может отсутствовать в истории.

`processes_presence_v1` — текущий живой состав процессов хоста. В `subscriber` и `mixed` экран берёт фоновый список отсюда, не дожидаясь полного снимка. Повторная сверка того же состава не добавляет строки в это представление и не добавляет события. `processes_gaps_v1` хранит интервалы, за которые полнота истории неизвестна: `ended_unix` пустой, пока разрыв не закрыт. Старые снимки `processes_census_v1` при этом сохраняются.

`processes_sources_v1` хранит состояние опросов отдельно от состояния объектов. Источники: `tracked`, `census`, `docker`. `state` — `ok`, `partial` или `unavailable`. Отказ Docker, в том числе `detail = access_denied`, не меняет список контейнеров. Полный список подтверждает отсутствие. Повторная запись уже опубликованного слота не создаёт вторую строку.

Сроки хранения независимы: снимки, события и замеры. Служебные перечисления процессов и старые строки опросов удаляются по кратчайшему из этих сроков. Последний слот каждого источника остаётся: это курсор опроса, и его удаление не сбрасывает расписание. Удаление служебных перечислений не возвращает уже подтверждённое отсутствие. Экземпляр удаляется только когда он уже не наблюдается и на него не ссылаются снимок, событие или замер. Очистка идёт ограниченными порциями. Сверка присутствия при обычном опросе смотрит живые экземпляры и затронутые ключи, а не всю накопленную историю.

Идентичность базы — `project_id` и `host_id`. Чужая пара при открытии писателем отвергается. Сроки хранения на существующей базе можно изменить: следующее открытие записывает новые значения.
