# Sprint 8 — демонстрационное развёртывание

**Обновление:** текущий HTTPS-стенд использует реальный каталог в ai_sales_live
через дополнительный compose.live.yaml. Команды/изоляция/границы —
[LIVE_CATALOG.md](LIVE_CATALOG.md). Ниже сохранена инструкция synthetic-контура;
команды с одним compose.demo.yaml переключают приложение обратно на учебную БД.

Контур предназначен **только для синтетических данных**. Рабочая `.env` не
попадает в образ; `.env.deploy`, сертификаты, пароли и backups исключены из Git.
БД фиксирована: `ai_sales_demo`, отдельный Compose project `ai-sales-demo`.
Это не многозастройщичный production и не допуск реальных контактов.

## Подготовка

Docker Engine / Compose v2; свободные порты 80/443; место для PostgreSQL, образов,
дампов и необязательной модели. Скопировать `.env.deploy.example` в `.env.deploy`.
Сгенерировать случайные SECRET_KEY (не менее 50 символов) и пароль БД, задать
точные ALLOWED_HOSTS (включая localhost для внутреннего healthcheck) и HTTPS origins.
DEBUG в deploy всегда False. База не публикует порт; Redis и модель также закрыты.
По умолчанию Nginx слушает только 127.0.0.1; внешний показ требует осознанного
DEMO_BIND_IP, firewall и корректного DNS. Не использовать `docker compose config`
без `--quiet` в публикуемых логах: интерполяция раскрывает переменные.

Положить сертификат и ключ в `deploy/tls/fullchain.pem` и `privkey.pem`.
Для локальной проверки допустим отдельный самоподписанный сертификат localhost
с SAN localhost/127.0.0.1; его нужно явно доверить проверяющему клиенту.
Для внешнего домена владелец инфраструктуры предоставляет действующий сертификат
и настраивает продление с `nginx -s reload`; автоматический ACME здесь не добавлен.
Не отключать проверку TLS для внешнего сервера.

Во всех командах ниже общий префикс:

```powershell
$demo = @('compose', '--env-file', '.env.deploy', '-f', 'compose.demo.yaml')
docker @demo build
docker @demo up -d postgres redis runtime
docker @demo run --rm web python manage.py check --deploy --fail-level ERROR
# Миграции применяются только этой явной командой, не при старте контейнеров.
docker @demo run --rm web python manage.py migrate --noinput
docker @demo run --rm web python manage.py collectstatic --noinput
docker @demo run --rm web python manage.py reset_deployment_demo --confirm-database ai_sales_demo
docker @demo up -d web worker beat nginx
docker @demo ps
```

Reset печатает случайные пароли demo_manager, b2b_manager, demo_realtor_1/2.
В check --deploy ожидаются только W005/W021: includeSubDomains/preload намеренно
не включены для демонстрации без контроля всех поддоменов; остальные предупреждения
разбирать перед запуском. Глобально эти предупреждения не подавляются.
Сохранить их приватно. Стандартные пароли и суперпользователь не создаются.
Сайт застройщика с виджетом: `/developer-demo/` (локально `https://localhost/developer-demo/`).
Страница подключает существующий `/static/chat/widget.js` к тому же HTTPS-сервису,
контейнерной модели и учебному каталогу. Нажать «Чат с консультантом» справа внизу.
Origin страницы должен входить в CHAT_WIDGET_ORIGINS; при отсутствии разрешения
страница показывает пояснение и ссылку на отдельный чат. Страница доступна только
при CHAT_SYNTHETIC_DEMO=True; иллюстрация и содержание явно демонстрационные.
Это same-origin показ виджета, не замена отдельной cross-site/browser-матрицы.

Покупатель: `/demo/`; вход: `/accounts/login/`; CRM: `/api/leads/crm/`;
кабинет: `/realtor/`; споры: `/realtor/disputes/`.

Остановка: `docker @demo stop`. Не применять `down -v` к неизвестному проекту.
Перед повторным сбросом остановить **web, worker, beat, nginx**, затем выполнить
reset и вновь поднять их. Сбрасывается вся выделенная demo-БД, поэтому другие
данные в ней хранить нельзя. Guard проверяет настройки, имя подключения и
`current_database()`; на config.settings/settings_checks команда отказывает.
Данные seed действуют 60 минут для каталога, материалы B2B — 14 суток.
Если закончился только срок учебного каталога, reset не нужен:

```powershell
docker @demo exec -T web python manage.py refresh_deployment_catalog
```

Команда разрешена только в synthetic config.settings_deploy, на ai_sales_demo
(включая current_database()), при точном совпадении двух проектов и 11 объектов
с исходным синтетическим seed: структура/типы/статусы/цены/площади/число комнат.
Меняет только catalog_synced_at двух учебных ЖК, без сети и без сброса диалогов,
заявок, фиксаций и брони. При изменённом составе отказывает; проданные/исчезнувшие
объекты не восстанавливает. Это не синхронизация с Domoplaner и никогда не команда
обновления реального каталога. Срок материалов не продлевает. Автоматического
продления нет: перед показом проверять свежесть и запускать команду явно.
Сроки и цены вымышленные и маркированы интерфейсом.

## Модель и лимиты

Без модели интерфейс показывает понятный отказ и контактную форму; это режим
проверки отказа, а не полноценный покупательский сценарий.
Чтобы включить единственный прежний OllamaAdapter:

```powershell
docker @demo --profile model up -d ollama
docker @demo --profile model exec ollama ollama pull qwen3:8b
```

После загрузки в `.env.deploy` выставить LLM_ENABLED=true и
LLM_ALLOW_LOOPBACK_HTTP=true; пересоздать web командой `up -d --force-recreate web`.
Ollama и web делят namespace runtime: запросы остаются на буквальном 127.0.0.1,
модель не слушает внешний интерфейс, политику адаптера не расширяли.
В profile model настроена одна NVIDIA GPU через deploy.resources.reservations.devices
(driver=nvidia, count=1, capabilities=[gpu]). Нужны Docker Desktop/WSL 2 с GPU
и совместимый драйвер; на машине без NVIDIA профиль модели в этой конфигурации
не запустится. Текущий стенд: RTX 4060 Ti 8 ГБ, Docker 29.5.3, Windows driver
621.14. Установку/обновление драйверов и WSL при подключении не выполняли.
При пересоздании runtime пересоздать web и ollama, затем Nginx (его upstream DNS
обновляется при старте). Для изменения только GPU достаточно пересоздать ollama:

```powershell
docker @demo --profile model config --quiet
docker @demo --profile model up -d --no-deps --force-recreate ollama
docker @demo --profile model exec ollama nvidia-smi
# Проверять во время/после запроса, пока модель ещё в памяти:
docker @demo --profile model exec ollama ollama ps
# Два синтетических запроса через прежний LLMClient, без записи диалогов/заявок:
Get-Content -Raw scripts/gpu_smoke.py | docker @demo exec -T web python -
```

Проверка 07.11.2026: qwen3:8b — 100% GPU, context 4096, size=size_vram
6499533824 байт. Ответы на короткий технический запрос: первый после restart
2.404 с (загрузка около 2 с), тёплый 0.175 с, по 6 выходных токенов.
Отчёт — ollama-gpu-smoke.json. Это не полный чат/качество/нагрузочный benchmark;
сравнения процентов CPU до/после не было. CPU продолжает участвовать в подготовке
запросов; недостаток VRAM/другие GPU-приложения могут изменить размещение модели.
Настройки контекста и выбранная модель не менялись.
Основание: [GPU в Compose](https://docs.docker.com/compose/how-tos/gpu-support/)
и [Ollama Docker](https://docs.ollama.com/docker).

4096 контекст, до 512 выходных токенов/вызов, 12 сообщений истории, 30 вызовов
на диалог, до 3 вызовов генерации и 4 tools на сообщение; embeddings отдельно
выключены. Глобальный слот модели один; занятость/timeout дают отказ и форму.
Timeout вызова 60 секунд; WSGI/Nginx 240 секунд покрывают последовательные вызовы.
Никаких платных API по умолчанию: стоимость токенов API не начисляется, но есть
расходы оборудования/электричества/хостинга/диска. Цена и мощность production
не согласованы; показатели из прежних отчётов не являются SLA этого контейнера.

## Проверка состояния и ошибки

`GET /health/ready/` проверяет PostgreSQL (включая наличие django_migrations) и
запись/чтение общего Redis; 200 либо обезличенный 503, Cache-Control: no-store.
Это не проверка качества модели или доставки CRM. Они проверяются отдельными
сценариями и outbox. Сеть БД без transaction pooling нужна advisory locks.
Nginx перезаписывает X-Forwarded-For/Proto, Django доверяет ровно одному proxy;
web не публикует порт. Cookie Secure/HttpOnly/Lax, HTTPS redirect и HSTS 1 час.

Логи Django в stdout: уровень, logger, тип исключения, файл/строка, без текста
исключения, SQL, тела запроса и контактов. Nginx access-log выключен, error-log crit.
Compose ограничивает app-логи 3×10 МБ; для системных Docker-логов владелец задаёт
общую ротацию daemon. Полные stack traces и запросы специально не сохраняются.
PostgreSQL не журналирует обычные SQL errors/параметры: они могут содержать
контакты даже в тексте ошибки приведения типов; обезличенный сигнал даёт Django.
Один beat, отдельный worker; outbox повторяет доставку, после 5 отказов нужен retry
менеджера. Broker содержит ID, а не контакты. Не включать Celery DEBUG.

## Резервное копирование и восстановление

Дамп custom-format PostgreSQL 17 включает схему и данные (также историю/контакты).
Хранить каталог backups с ограниченным доступом, шифрованную внешнюю копию,
не передавать в чат. Срок хранения/расписание/ответственный должны быть назначены
до пилота; автоматическое удаление копий здесь не выполняется.

```powershell
docker @demo exec -T postgres sh /opt/demo_backup.sh backup
# Подставить выведенное имя файла; verify создаёт только ai_sales_restore_check.
docker @demo exec -T postgres sh /opt/demo_backup.sh verify demo-YYYYMMDDTHHMMSSZ.dump
```

verify отказывает, если scratch-БД уже существует; pg_restore работает с
--exit-on-error, восстанавливает индексы/constraints; выводятся количества
миграций, пользователей и квартир. Scratch удаляется trap после завершения.
Наличие файла и успешный pg_restore --list не заменяют этот прогон.

Восстановление именно demo-БД (предварительно сделать свежую копию):

```powershell
docker @demo stop nginx web worker beat
docker @demo exec -T postgres sh /opt/demo_backup.sh restore demo-YYYYMMDDTHHMMSSZ.dump ai_sales_demo
docker @demo up -d web worker beat nginx
```

Restore атомарен (--single-transaction), целевое имя фиксировано; не выполняет
рабочие миграции. Если копия сделана до accounts/0004 или другой версии схемы,
после восстановления до запуска web явно выполнить `docker @demo run --rm --no-deps web python manage.py migrate --noinput`
только для ai_sales_demo. Старые закрытые споры миграция не подтверждает. После восстановления проверить health, входы, оба сценария,
количества записей и уникальность заявки/брони. PostgreSQL globals/роли/сертификаты/
настройки не входят в pg_dump: сохраняются отдельно владельцем инфраструктуры.
Основание: [pg_dump](https://www.postgresql.org/docs/17/app-pgdump.html),
[pg_restore](https://www.postgresql.org/docs/17/app-pgrestore.html),
[Django deployment checklist](https://docs.djangoproject.com/en/dev/howto/deployment/checklist/).

## Порядок показа и приёмки

1. Новый seed; health 200, HTTPS и статика доступны; записать версии/время/commit.
2. Покупатель: свободный запрос → реальные серверные карточки синтетического seed →
   уточнение бюджета/пожелания → источники либо честное отсутствие данных → выбор →
   preview → явное согласие/confirm → одна заявка с историей → CRMReceipt после worker.
   Отказ от согласия не создаёт заявку; повтор submit не создаёт дубль.
   В том же чате на экране успеха нажать «Создать ещё одно обращение», заполнить
   новую форму, повторно проверить данные и согласиться: должна появиться вторая
   заявка. Старые история/согласие/снимки первой сохранены; второй submit не создаёт
   третью заявку. Это обращение менеджеру, а не подтверждение брони квартиры.
3. Риелтор 1: вход, закрытые материалы, фиксация тестового клиента, повтор без
   продления, учебная бронь. Риелтор 2: чужой ID недоступен, тот же телефон создаёт
   конфликт, та же квартира не бронируется дважды. Менеджер разбирает спор; затем
   отмена/истечение и повторная бронь по правилам сервера.
4. Отключённая/недоступная модель → форма; CRM failure before/after → outbox retry
   без дублирования receipt (подробности BOOKING_DELIVERY.md). Проверить worker/beat.
5. Backup → verify → остановка writers → restore → повтор health и входов.
6. Отдельно выполнить матрицу WIDGET.md и контрольные вопросы
   docs/sprint0/control_cases.json. Старые development/holdout v1 — регрессия,
   не независимый новый holdout; semantic review обязателен.

Каждый пункт фиксируется как passed/failed/not_run. Автотесты с подменённой моделью
не подтверждают качество фактического диалога; наличие Compose не подтверждает
внешнее развёртывание. Полная готовность Sprint 8 требует обоих сценариев именно
на развёрнутом контуре с моделью и проверенных ответов на контрольные вопросы.

Повторяемая HTTPS-проверка без браузерного рендера (только localhost, свежий seed,
файл аккаунтов — приватно сохранённый вывод reset):

```powershell
.venv/Scripts/python.exe scripts/deployment_smoke.py --accounts .secrets/demo-accounts.txt --ca deploy/tls/fullchain.pem --output docs/deployment-smoke.json
# После backup/restore, без повторного создания заявок и фиксаций:
.venv/Scripts/python.exe scripts/deployment_smoke.py --accounts .secrets/demo-accounts.txt --ca deploy/tls/fullchain.pem --output docs/deployment-restore-smoke.json --verify-only
```

Первый скрипт создаёт синтетические данные, проверяет права/конфликты/повторы,
явное согласие и реальную доставку worker. Отчёты не содержат паролей/контактов.
model_cards_present=false означает, что покупательский поиск моделью не проверен.
release_allowed всегда false: конечная приёмка — по полному протоколу.

## До реальных персональных данных

Владелец продукта должен отдельно утвердить оператора и цели/состав данных,
правовое основание и текст согласия, сроки хранения истории/контактов/логов/копий,
удаление и обращения субъектов, роли/доступы, размещение инфраструктуры,
перечень получателей и передачу LLM-провайдеру (включая историю и embeddings),
условия договора/хранения провайдером и ответственного за инциденты.
Это список нерешённых продуктовых вопросов, не юридическое заключение.
До согласования использовать только синтетические имена и тестовые телефоны.
