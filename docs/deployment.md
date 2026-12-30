# Deployment notes — MWP

Адаптируйте шаблон `deploy/watch-dog.service` и TOML для своего проекта.

## Размещение файлов

Поддерживаются два варианта размещения.

- **Компактный.** Код, виртуальное окружение, конфигурация и данные хранятся в одном каталоге, например `/home/user/WatchDog`.
- **Раздельный.** Код, конфигурация и данные хранятся в отдельных каталогах, например `/opt/watch-dog`, `/etc/watch-dog` и `/var/lib/watch-dog`.

Пути задаются в TOML, параметрах запуска и systemd-unit.

| Что задаётся | Где задаётся |
|---|---|
| Файл конфигурации | CLI `--config` |
| SQLite-журнал | TOML `journal_path` |
| Текстовый лог | Необязательный TOML-параметр `log_path` |
| Наблюдаемые пути, рабочие каталоги адаптеров, CA | TOML `path`, `cwd`, `ca_file` соответствующих проверок |
| Python, точка запуска, рабочий каталог и пользователь службы | `ExecStart`, `WorkingDirectory`, `User`/`Group` в systemd-unit |
| Файл переменных окружения | `EnvironmentFile` в systemd-unit или окружение при ручном запуске |
| Каталог export v1 | TOML `[export].root` или `--output`. Имя поколения задаёт только `--generation`. `period_seconds` не запускает расписание |
| Health JSON DataSaver | TOML проверки `kind = "datasaver"`, поле `path` |

Абсолютные пути используются как указано. Относительные `journal_path`, `path`, `cwd`, `ca_file` и `[export].root` разрешаются относительно файла TOML, независимо от текущей директории запуска.

Для компактного размещения можно задать `journal_path = "data/watch-dog.sqlite3"`, для раздельного — `journal_path = "/var/lib/watch-dog/watch-dog.sqlite3"`.

Скопируйте [компактный](../examples/watch-dog-dense.toml) или [раздельный](../examples/watch-dog-native.toml) пример в каталог конфигурации. Назовите файл `watch-dog.toml` или укажите его через `--config`.

## Порядок развёртывания

Команды ниже доступны через `python -m watch_dog` и `python main.py`.

1. Создать собственный venv Python 3.14 вне Docker-стека сайта, установить wheel с нужными extras.
2. Создать конфиг проекта с отдельным writable state-dir/project_id. Пароли в защищённом EnvironmentFile; в TOML — только имена env.
3. Выполнить config-check, once, status/history. В изолированной среде проверить переходы сервисов и фактические права пользователей reader/writer.
4. Legacy: dry-run, отдельный target, сверка rejected/conflicts/UTC. Постоянный source-id; исходники сохранить.
5. Адаптировать User/Group/WorkingDirectory/ExecStart шаблона. Наблюдатель и SQLite находятся на хосте, не требуют запущенных Django/MySQL/Docker. Проверить systemd-analyze verify и реальное поведение restart/SIGTERM на Linux.
6. Django подключает reader или SQLite views read-only. Web-запрос не выполняет живые пробы. Проверить WAL и права на файлы/директорию под фактическими пользователями.
7. При переходе не оставлять двух писателей нового журнала. Откат — старый процесс и сохранённый старый файл, без перезаписывания исходника.

Один writer на journal_path; импорт использует тот же lock. Читатель lock не берёт. Оставшийся lock-файл нормален: блокировка принадлежит ОС, не наличию файла.

Exit: 0 команда успешна (сервис может иметь fail); 2 config/input; 3 storage/lock; 4 legacy rejected/conflicts. Сервисные fail не должны вызывать restart WatchDog. config-check не обращается к сети, но проверяет наличие runtime-драйверов/секретов.

Порядок проверки установки и сценарии приёмки описаны в [verification.md](verification.md).

## Доступность внешнего HTTPS

Чтобы получать отдельный результат исходящего HTTPS, добавьте проверку в конфиг, например в `/home/user/WatchDog/watch-dog.toml`:

```toml
[[checks]]
id = "external-https"
kind = "http"
url = "https://example.com/"
timeout_seconds = 5
```

WatchDog выполнит проверку в каждом штатном проходе. Замените пример URL на адрес, доступность которого нужно наблюдать. Успех подтверждает доступность этого адреса с сервера по DNS, TCP, TLS и HTTP. Отказ может относиться к сайту, DNS или маршруту. Сравнивайте его с результатами локальных проверок. Встроенная проба требует успешного конечного ответа в UTF-8. Без `max_body_bytes` глубина чтения — 64 КиБ: длинное тело обрабатывается по префиксу, если не задан `strict_body_limit = true`. Положительное число задаёт другую глубину, а `"auto"` читает тело до конца в пределах дедлайна проверки. По умолчанию редирект не ожидается (`allowed_redirects = 0` → `unexpected_redirect`). Если целевая страница отдаёт 302, задайте небольшой `allowed_redirects` или укажите конечный URL.

Перед включением выполните `config-check` на обновлённом конфиге в окружении службы. Для подхвата TOML нужен перезапуск только `watch-dog.service`. После перезапуска проверьте появление `external-https` в журнале и свежесть остальных проверок.

## ICMP

Проверка `kind = "ping"` шлёт один короткий Echo Request из самого процесса. Внешняя команда `ping` не нужна. На Windows это `IcmpSendEcho` и `Icmp6SendEcho2`; отдельное право обычно не требуется. На Linux сокет `SOCK_DGRAM` с `IPPROTO_ICMP` / `IPPROTO_ICMPV6` открывается без root, если идентификатор группы службы попадает в [net.ipv4.ping_group_range](https://docs.kernel.org/networking/ip-sysctl.html#ip-variables). Тот же диапазон действует и для IPv6. Узнать текущие границы:

```sh
sysctl net.ipv4.ping_group_range
```

Если служба получает `icmp_unavailable`, расширьте диапазон так, чтобы в него входил gid пользователя WatchDog, например `sysctl net.ipv4.ping_group_range='0 2147483647'`, и сохраните значение средствами ОС. Это отказ самой проверки, а не недоступность узла: соседние проверки продолжают работать. Имя с несколькими адресами выбирается стабильно: сначала IPv4, затем IPv6, внутри семейства — наименьший адрес. Подробности и слотовое расписание — в [настройках](configuration.md#icmp).

## Системные метрики

Сборщик запускается отдельно от `watch-dog run` и пишет другую SQLite. Отказ сборщика не останавливает сервисные проверки. Extra `metrics` ставит `psutil`. Если включены CPU, память, swap, диски, активность swap, сеть, ядра или температура, а пакета нет, процесс завершается с кодом 2 и печатает команду установки extra. Тома и SMART от `psutil` не зависят. SMART вызывает `smartctl --scan -j` и `smartctl -j -a`, когда эта программа есть, и передаёт тип устройства из `--scan`. Опрос только читает: самотестирование не запускается и настройки диска не меняются. Нет программы, таймаут или ответ не JSON — `source_error`, сбор остальных групп продолжается. На Windows ряды обмена со swap не пишутся: тамошние `sin`/`sout` не являются измерением.

Ручной запуск на Windows и Linux:

```powershell
uv sync --locked --extra metrics
uv run --locked --extra metrics python -m watch_dog.metrics run --config examples/watch-dog-metrics.toml
```

Без `--config` команда ищет `watch-dog-metrics.toml` в текущем каталоге. `storage.path` считается от папки этого файла. При запуске именно этой команды база окажется в `examples/data/watch-dog-metrics.sqlite3`. Для копии конфига в корне путь будет `data/watch-dog-metrics.sqlite3`.

Компактное размещение: конфиг и база лежат в каталоге установки, например `/home/user/WatchDog/watch-dog-metrics.toml` и `data/watch-dog-metrics.sqlite3`. Раздельное: конфиг `/etc/watch-dog/watch-dog-metrics.toml`, база `/var/lib/watch-dog/metrics.sqlite3`. Поведение сборщика от этого не меняется.

Автозапуск на Linux — отдельный unit [watch-dog-metrics.service.example](../deploy/watch-dog-metrics.service.example). Его копируют и правят пути. На Windows предусмотрен ручной запуск. Для компактной установки конфиг, пакеты и база могут лежать в `/home/user/WatchDog/metrics`.

Чтобы задать состав сетевых сводок, укажите имена интерфейсов и мостов из вашей установки в секции `[network]`:

```toml
[network]
external = ["eth1"]
docker = ["br-example1", "br-example2"]
```

Без `external` Linux берёт каждый самостоятельный физический интерфейс: в sysfs есть `device`, нет master и нет типа вроде bridge или veth. Смена имени одной такой карты, как `eth0` на `eth1`, попадает в сводку со следующим сопоставимым отсчётом. Первый отсчёт нового имени только запоминает счётчики и не считает скорость от прежнего интерфейса. Вторая такая карта попадает в ту же сводку. Пока выбор по маршруту по умолчанию не задан, используйте явный `external` для выбора конкретного интерфейса. Ручной список по-прежнему важнее автообнаружения.

При пересоздании Docker-сети имя моста может смениться. Linux использует `ip -json -details link show` из iproute2 для распознавания veth и связи интерфейсов. При отсутствии данных о типе неизвестный интерфейс остаётся в детальных рядах. `disk.include` и `network.include` при необходимости задают точные списки детальных источников. Имена из сетевых сводок должны входить в `network.include`, если этот список задан.

Чтение из SQLite описано в [metrics reader v1](contracts/metrics-reader-v1.md). Для просмотра в Visual передайте `--metrics PATH` и нажмите `m`. При изменении периода ряда или ширины ступеней хранения используйте новую базу.

### Живой просмотр локального компьютера

Из корня проекта в первом терминале запустите сборщик:

```powershell
uv run --locked --extra metrics --extra visual -m watch_dog.metrics run --config examples/metrics-live.toml
```

Во втором терминале откройте Visual и нажмите `m`:

```powershell
uv run --locked --extra metrics --extra visual -m watch_dog visual --config examples/visual-live.toml --metrics data/metrics-live/metrics.sqlite3
```

Этот пример хранит 15 минут истории в `data/metrics-live/metrics.sqlite3`.

Выход из Visual — `q`, остановка сборщика — `Ctrl+C` в первом терминале.

## Процессы и контейнеры

Сборщик запускается отдельно от `watch-dog run` и от сборщика метрик. У него своя SQLite. Отказ этого процесса не останавливает сервисные проверки и не останавливает запись метрик. Ему нужен extra `metrics`: он ставит `psutil`. Без пакета процесс завершается с кодом 2 и печатает команду установки.

```powershell
uv sync --locked --extra metrics
uv run --locked --extra metrics python -m watch_dog.processes run --config examples/watch-dog-processes.toml
```

Без `--config` команда ищет `watch-dog-processes.toml` в текущем каталоге. Путь базы считается от папки этого файла. При запуске именно этой команды база окажется в `examples/data/watch-dog-processes.sqlite3`. Для копии конфига в корне путь будет `data/watch-dog-processes.sqlite3`. Для пробы без Docker есть [отдельный пример](first-run.md#три-базы-в-одном-visual).

Три расписания независимы. По умолчанию наблюдаемые правила опрашиваются раз в 60 секунд, фоновый снимок присутствия — раз в 600 секунд, Docker — раз в 30 секунд. Явное `docker.enabled = false` выключает и контейнеры, и автоматическое наблюдение за локальным движком. Зависший опрос Docker или недоступный `systemctl` не отменяют опрос процессов хоста.

Режим `[census].mode` по умолчанию `scanner`. `subscriber` и `mixed` на Linux подписываются на process connector ядра: отдельный пакет и root для этого не нужны. На Windows они подписываются на ETW `Microsoft-Windows-Kernel-Process`; сессию открывает администратор, отдельный пакет не нужен. Если подписка недоступна, сборщик не подменяет её периодическим снимком. Ручная сверка на Linux не останавливает службу:

```sh
systemctl kill -s HUP watch-dog-processes.service
```

`SIGHUP` только ставит запрос рабочему циклу. В `scanner` он публикует ещё не записанный слот. В `subscriber` и `mixed` выполняет одну полную сверку; повторы во время сверки объединяются. `SIGTERM` остаётся штатной остановкой.

На Linux правило указывает `systemd_unit`. На Windows — абсолютный `executable`. Одно и то же правило может содержать оба поля; для текущей ОС используется её поле. Пример правила Nginx выключен. Движок Docker добавляется сам, когда на хосте однозначно видна служба `docker.service` или один процесс `dockerd` / `dockerd.exe` / `com.docker.service`.

Чтение из SQLite описано в [processes reader v1](contracts/processes-reader-v1.md). Для просмотра в Visual передайте `--processes PATH` и нажмите `p`.

Автозапуск на Linux — отдельный unit [watch-dog-processes.service.example](../deploy/watch-dog-processes.service.example). Его копируют и правят пути. Он не подменяет `watch-dog.service` и `watch-dog-metrics.service`. На Windows предусмотрен ручной запуск.

Компактное размещение: конфиг и база в каталоге установки, например `/home/user/WatchDog/watch-dog-processes.toml` и `data/watch-dog-processes.sqlite3`. Раздельное: конфиг `/etc/watch-dog/watch-dog-processes.toml`, база `/var/lib/watch-dog/processes.sqlite3`.

### Откат

Откат касается только нового сборщика.

```sh
sudo systemctl disable --now watch-dog-processes.service
```

`watch-dog.service` и `watch-dog-metrics.service` при этом не останавливать. Их базы не входят в этот unit. Каталог базы процессов можно оставить для разбора или удалить: в нём нет журнала проверок и нет метрик хоста. Пока unit выключен, наблюдение за процессами просто не пишется; проверки сервисов и метрики продолжаются.
