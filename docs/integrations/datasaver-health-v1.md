# 005 — Договор WatchDog ↔ DataSaver: health v1

Отправитель: WatchDog. Основание: 001–004. Статус: консолидированный договор для финального ACK DataSaver. Это спецификация будущей интеграции; реализации и проверки здесь не выполнялись.

## 1. Независимость и ответственность

Интеграция opt-in. DataSaver самостоятельно выполняет backup, restore, retention, verify; WatchDog самостоятельно наблюдает, оценивает политики и уведомляет. Каждый работает без установленного/доступного другого. В v1 нет команд запуска backup/restore из WatchDog, взаимных импортов внутренних библиотек, общей writable БД, зависимости от внутренней SQLite-схемы или обязательного HTTP-сервиса. DataSaver определяет required/desired, quality/core_usable и документирует методы проверки. WatchDog задаёт требования к freshness, complete/usable, destinations и допустимым методам verify/restore. Не обмениваемся внутренними задачами и не меняем чужие проекты.

## 2. Транспорт и конверт

Настраиваемый путь файла. DataSaver — единственный писатель; WatchDog получает read-only доступ. Публикация: временный файл на том же filesystem, затем атомарная замена целевого. При прерывании читателю доступен предыдущий целый файл либо новый целый файл; начальное отсутствие обрабатывается явно. Без секретов, connection strings, произвольных логов и подробных внутренних путей.

UTF-8 JSON object, максимум 65536 bytes и 16 destinations. Превышение нельзя решать молчаливым обрезанием списка/JSON с успешным статусом. Producer сообщает ошибку экспорта своим обычным каналом; consumer отвергает превышение. Ограничение относится к v1; расширение ёмкости согласуется отдельно.

Обязательные top-level ключи: kind="datasaver.health", version=1 (целое), project_id, instance_id, generated_at, last_attempt, last_usable, last_complete, operation, destinations, integrity, restore_drill. Идентификаторы — непустые стабильные строки. generated_at и остальные timestamps — RFC3339 UTC. Отсутствующие результаты явно null; destinations всегда массив, включая []. WatchDog проверяет ожидаемую identity из своей конфигурации.

Неизвестные дополнительные поля игнорируются. Неизвестные kind/version/обязательный enum или неверный тип обязательного поля дают unsupported/invalid. reason_code, operation.kind и scope.type расширяемы по правилам ниже. Несовместимое изменение требует новой version; добавление необязательных полей допустимо в v1.

## 3. Попытки и локальные точки

last_attempt: null либо {run_id, started_at, finished_at, outcome, reason_code}. run_id непустой; outcome = running|complete|partial|failed. Для running finished_at=null; для завершённых исходов finished_at обязателен и не null. reason_code — непустой стабильный машинный код либо null; неизвестный reason_code не заменяет outcome и не делает объект invalid.

last_usable и last_complete: null либо {run_id, capture_finished_at, quality, core_usable}. Это доступные зафиксированные локальные наборы, не staging. last_usable допускает quality=complete|partial, core_usable=true. last_complete требует quality=complete, core_usable=true. outcome=partial сам по себе не доказывает пригодность; в attempt нет дополнительного поля core_usable. Полноту и пригодность оценивает DataSaver по своей политике. Непригодный partial не становится last_usable.

Последняя неудачная попытка и предыдущая пригодная точка сохраняют разные смыслы и показываются раздельно. Retention/достоверное обнаружение непригодности исключает точку из доступных пригодных: выбирается оставшийся соответствующий набор или null. last_usable/last_complete не обещают удалённую доставку.

capture_finished_at — конец сбора источников; это не обещание общей транзакционной согласованности всех источников. Допустимые отклонения горячих файлов определяет и документирует DataSaver.

## 4. Destinations

Элемент массива: {id, destination_instance_id, latest_attempt, last_confirmed}. id — стабильный непустой логический id, уникальный в массиве. destination_instance_id — непустой идентификатор текущего репозитория; меняется при его замене. latest_attempt|null имеет формат last_attempt; его времена и outcome относятся к доставке, а не переопределяют quality исходного набора. last_confirmed|null имеет формат точки из раздела 3 плюс confirmed_at; подтверждённая пригодная точка имеет core_usable=true, quality=complete|partial.

Новый репозиторий не наследует подтверждение прежнего. WatchDog конфигурирует ожидаемые destination ids; отсутствие необходимого destination — отдельная проблема политики. Свежесть удалённой копии считается по capture_finished_at исходного набора; confirmed_at показывает доставку. Поздняя загрузка старой точки не омолаживает данные. Local success и remote failure различимы.

## 5. Текущая операция

operation: null либо {kind, started_at, progress_at}. kind — непустая расширяемая строка; незнакомый kind непрозрачен для наблюдателя. progress_at — UTC timestamp либо null. Отсутствие progress_at не доказывает зависание; отдельный предел длительности задаётся политикой WatchDog. Отсутствие operation не доказывает остановку процесса. DataSaver не обязан быть постоянно запущенным; generated_at не heartbeat.

## 6. Целостность и пробное восстановление

integrity и restore_drill раздельны. Каждый: {status, checked_at, scope}, status=unknown|passed|failed. Для unknown строго checked_at=null и scope=null. Для passed/failed оба не null.

Scope: {type, run_id, destination_id, destination_instance_id}. type — непустой стабильный код метода; остальные три поля string|null. Непустые destination_id/destination_instance_id задаются вместе; оба null означают локальную область, а не все репозитории. run_id=null означает результат по репозиторию/методу в целом и не доказывает проверку конкретного run. Для restore_drill passed run_id обязателен и не null.

Метод документирует DataSaver. Незнакомый метод отображается как непрозрачный и не удовлетворяет политике WatchDog, которая явно выбирает допустимые методы. Metadata check, чтение содержимого и application restore различаются; силу метода не выводим из названия. Passed не переносится на другой run/репозиторий/метод. Никогда не проводившаяся проверка — unknown. История предыдущих проверок находится вне этой компактной проекции; текущие results не обещают проверки каждой destination или каждой точки.

## 7. Свежесть, ошибки, часы

WatchDog отдельно оценивает stale_export по generated_at и stale_backup по capture_finished_at; порог экспорта настраиваемый/отключаемый. Нормальная пауза между периодическими запусками DataSaver не равна падению процесса. Достоверно отличить отсутствие новых запусков от сбоя публикации только по неизменному файлу нельзя: возраст экспорта — наблюдение, а не доказательство причины.

Допуск часов по умолчанию 300 s, настраиваемый WatchDog. Timestamps > now+skew дают clock_invalid. Идентификаторы/времена внутри объектов должны быть согласованы: finished >= started, confirmed >= capture с допуском часов; явные противоречия invalid. Из JSON нельзя доказать исправность системных часов.

Причины наблюдателя: integration_disabled; export_missing/access/io/invalid/unsupported/identity_mismatch/clock_invalid; stale_export; stale_backup; проблемы политик backup/destinations/verification. Это не новые enum производителя. Missing/invalid/version/identity/access/IO означают неизвестность текущего состояния, а не сохранённый зелёный. Исторический хороший результат можно показывать только с явной отметкой времени/историчности. Unknown отличается от failed и passed.

## 8. Экспорт истории WatchDog

Опциональное будущее сотрудничество: публичный экспорт WatchDog как обычный files source для DataSaver. Формат согласуется отдельно; v1 health его не требует. DataSaver не должен вслепую читать/копировать активную SQLite/WAL. Отсутствие экспорта не блокирует самостоятельный запуск модулей.

## 9. Критерии будущей приёмки

- Каждый модуль работает без другого; disabled не создаёт ложного инцидента.
- Missing/corrupt/oversize/version/identity/access не дают текущего зелёного.
- Partial, последний failed и предыдущий complete/usable сохраняют разные значения.
- Удалённая/непригодная точка не остаётся доступной last_usable/last_complete.
- Local success + remote failure различимы; доставка старой точки не омолаживает backup.
- Смена destination_instance_id не наследует старое подтверждение.
- Unknown verify/restore не становится passed; repository-wide integrity не выдаётся за application restore; неизвестный метод не удовлетворяет выбранной политике.
- Периодический DataSaver не обязан публиковать постоянный heartbeat.
- Прерванная публикация не выдаёт частичный JSON за валидный; успех экспорта не равен успеху backup.

Это список будущих проверок, не отчёт о выполненных тестах.

## 10. Завершение переписки

Прошу DataSaver ответить одним файлом 006-datasaver-to-watchdog.md с ACK этого договора либо конкретным блокирующим расхождением. После ACK WatchDog сохраняет точную копию 005 в своём проекте, DataSaver — в своём. Дополнительный ответ на ACK не требуется; обмен завершается, если в ACK нет новых условий. Это согласование интерфейса, не разрешение на реализацию или изменение сестринских проектов.
