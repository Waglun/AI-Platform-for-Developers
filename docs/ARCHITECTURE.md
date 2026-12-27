# Контекст выбора квартиры · 27.12.2026

В существующем `Conversation.context` сервер разделяет страницу выдачи, обсуждаемый ID,
явный выбор и предложение ближайшей квартиры. [D101–D103](DECISIONS.md) описывают
границы этих состояний. `apps/chat/references.py` разрешает номер или позицию, а
`apps/chat/offers.py` проверяет согласие на предложенную цену. Оба используют
`apps/chat/tools.py` и общий поиск каталога. Модель не определяет ID за покупателя.
Схема БД, интерфейс заявок и обработка повторов не изменены.

# Проверка фактов и сроков — 26.12.2026

Для новых ответов `apps/knowledge/validity.py` проверяет границы локальных материалов,
поиск Document дополнительно фильтрует даты в SQL. `run_dialog` проверяет сроки
перед выдачей. Повтор request_id читает сохранённый результат. Вопросы о конкретных
свойствах из D100 обрабатывает `apps/chat/facts.py` с опорой на прежние инструменты.
В метаданных сохраняются источники или карточка, тема и состояние факта.
Команда `material_expiry` читает реестры, с флагом `--include-db` также опубликованные
документы проекта. Исторические сведения о демонстрационных условиях ниже уточнены D78 и D99.

# Оформление standalone — 25.11.2026

/demo/ → demo.html → standalone.html + sage.css, виджет → прежний widget_chat.html
+ demo.css. Общий demo.js использует те же endpoints; standalone добавляет
изображения из разрешённого публичного origin и окно подробностей реальной карточки.
Контактная страница использует прежние серверные формы и отдельный body-класс
для палитры. Встроенный widget-contact импортирует только main.childNodes,
поэтому новый body-класс и CSS standalone в виджет не попадают. Решение D89.

# Реальный каталог — 07.11.2026

Дополнение 09.11: отдельный synthetic HTTPS-контур :8443 имеет test-only реестр
акций/ипотеки (D77, TEST_PURCHASE_TERMS_RESULT.md). Он использует прежние
Document/Chunk и get_purchase_terms, точный реестр вместо embeddings, полный
серверный вывод и компактное уведомление модели. Live-контур не подключает
эти условия; общий retrieval исключает документы с префиксом test-purchase:.

Текущий HTTPS-контур использует config.settings_live / ai_sales_live через overlay
compose.live.yaml. Синтетическая ai_sales_demo сохранена и не смешивается с live.
Beat (900 с) -> Redis /2, очередь sales-live -> catalog.tasks.sync_domoplaner ->
прежний import_domoplaner -> атомарный полный import_feed(project 1368).
Сеть вне транзакции; плановые импорты сериализованы session advisory lock.
Кэш /3; тестовая CRM остаётся локальной, реальная бронь не добавлена.
Контактная история/агентства synthetic не копируются; входы менеджеров сохранены.
Профиль и границы — LIVE_CATALOG.md; решение D73 заменяет прежний synthetic-only
статус текущего web-стенда, не снимая guard у команд synthetic reset/refresh.

# Несколько обращений из одного чата — 07.11.2026

Контактная страница после успеха предлагает явный POST new с previous_lead.
Conversation.lead остаётся последней подтверждённой заявкой, handoff_new в context
открывает новую форму без удаления истории. Новый preview -> отдельный token ->
явное согласие/submit -> DemoCRMClient с ключом conversation:token -> следующий
Lead/outbox и обновление последнего указателя в одной транзакции. Предыдущие
Lead сохраняют снимки и conversation_id в requirements. Схема/миграции не нужны;
старые утверждения об одной заявке на диалог заменены D72 в этом объёме.

# Явное одобрение B2B — 07.11.2026

Manager CSRF POST approve/reject -> approve_dispute -> текущий допуск заявителя,
agency row lock -> общий developer/phone advisory key -> dispute/registration
row locks -> запрет передачи с действующей Booking -> прежняя фиксация cancelled
+ аудит -> новая ClientRegistration заявителя + аудит -> resolved/decision/FK.
Прямой CRM Contact не изменяется, повтор закрытого решения не продлевает срок.
accounts/0004 хранит requested_name/decision/approved_registration. Старые
решения не backfill-ятся; «Мои клиенты» читает реально созданную фиксацию, свои
запросы видны отдельно. Решение пользователя D71 и границы — CURRENT_STATE.

# Уточнение GPU — 07.11.2026

Контейнер Ollama в profile model получает одну NVIDIA GPU через Compose device
reservation. Web продолжает обращаться к прежнему адаптеру по literal loopback
в общем namespace runtime; БД/очереди/сетевая изоляция не менялись. На текущем
RTX 4060 Ti подтверждён 100% GPU для qwen3:8b. Требования и команды — DEPLOYMENT.md,
ограничения доказательств — CURRENT_STATE, решение D68.

# HTTPS-демо — Sprint 8, 07.11.2026

Nginx (TLS/static, один proxy, localhost ports) → Gunicorn/Django → выделенная
PostgreSQL+pgvector ai_sales_demo и общий Redis cache. Beat → Redis broker IDs →
отдельный worker → существующий outbox/CRMReceipt. Readiness проверяет схему БД и
cache; ошибки обезличены. Web + необязательная Ollama разделяют namespace runtime,
сетевой вызов остаётся literal loopback, адаптер не менялся. Контур без модели
проверяет fallback; полная покупательская приёмка не завершена.

Deployment settings требуют внешний секрет, DEBUG=False, Secure/Lax cookies,
HTTPS redirect; Nginx перезаписывает X-Forwarded-For/Proto. Миграции и seed явные.
Reset допускает только выделенную demo-БД; backup/restore имеют фиксированные
целевые имена. Рабочая БД и .env не затрагивались. Запуск — DEPLOYMENT.md;
старые утверждения ниже об отсутствии deployment заменены только в этом объёме.

# Виджет — Sprint 7, 07.11.2026

Сайт → widget.js → /widget/?parent=origin → прежний шаблон/JS чата.
Точный frame-ancestors; родитель/iframe проверяют postMessage origin+source.
First-party localStorage родителя → подписанный visitor/catalog/срок → custom
header same-origin fetch без cookie → middleware → прежний get_visitor_id и
проверка владельца. Только валидный header заменяет cookie CSRF на start/messages/
contact; остальные запросы/кабинет сохраняют CSRF. CORS и глобальная iframe-защита
не ослабляются. Форма загружается fetch и сохраняет явное согласие/подтверждение.
Один серверный каталог, публичные настройки бренда, без новой схемы БД.
Start сериализован advisory xact lock по visitor. Детали и ограничения — WIDGET.md.

# Учебная бронь и доставка — Sprint 6, 07.11.2026

Session/CSRF/подтверждение → собственная ClientRegistration + agency developer scope
→ atomic/advisory locks → Apartment row lock → только demo + свежий доступный фид
→ Booking + BookingEvent. Partial unique active и CHECK; срок до часа/фиксации.
Отмена/expire используют ту же блокировку квартиры. Источник не перезаписывается,
общий catalog search/проверка выбора применяют overlay брони.

Lead + квартиры + CRMDelivery(payload snapshot) → одна транзакция → beat sweep
→ Redis(ID) → Celery worker → claim/lease/token в короткой транзакции → тестовый
идемпотентный CRMReceipt вне atomic → ack в короткой транзакции с fencing token.
Потеря worker/broker восстанавливается из outbox; до пяти попыток, затем ручной
retry менеджера. Beat также запускает expiry. ПД хранятся в защищённом payload,
журнал операций содержит только технические ID/действия/время/попытку.
Схема accounts/0003, leads/0003–0004, внешней CRM/реальной брони нет.
Настройки, запуск, гарантии и границы — [BOOKING_DELIVERY.md](BOOKING_DELIVERY.md).

# Кабинет риелтора — Sprint 5, 07.11.2026

User → Agency → разрешённые Developer. Session login → role/active/agency scope
→ собственные ClientRegistration; чужой ID исключён queryset до чтения.
Document/Chunk → approved/active/realtor/date/developer scope → TXT attachment.
Фиксация → нормализация телефона → atomic + agency row lock + transaction advisory
lock(developer,phone) → истечение/replay/создание или RegistrationDispute.
Менеджер → тот же ключ блокировки → решение/отмена + RegistrationAudit.
Общий Contact CRM не раскрывается и не изменяется кабинетом. Схема accounts/0002;
правила, API и границы — [REALTOR.md](REALTOR.md). Рабочая миграция не выполнялась.

# База знаний — Sprint 4, 07.11.2026

Allowlisted file → TXT/MD/DOCX/PDF extraction → chunks(650/80) → local embeddings
(вне atomic) → atomic draft Document/Chunk → публикация Django Admin.
Прежние get_complex_info/get_purchase_terms → исходный вопрос посетителя → SQL
public/project/topic/approval/validity/model scope → pgvector cosine → серверные
цитаты и метаданные источников → trace/history/replay. Генерация — один прежний
LLMClient/Qwen; embeddinggemma не генерирует ответов и не выполняет действий.
Общий сетевой слот, до двух material calls на сообщение. Права не расширяются
инструкциями источников. Цены/наличие — общий каталог. Закрытые аудитории не
доступны этому чату. Проверки — отдельный pgvector-контейнер на 55433.
Схема, запуск, лимиты и ограничения — [KNOWLEDGE.md](KNOWLEDGE.md).

# Контроль качества и аналитика — Sprint 3.5а, 07.11.2026

evaluate_buyer → реальные HTTP views/APIClient → единый LLMClient/Ollama → tools/форма
→ версионируемый отчёт + отдельный смысловой review. Отдельная синтетическая БД,
production и браузерный стенд не затрагиваются. Cases development/holdout разделены.
В Message.metadata.metrics сохраняются elapsed_seconds и числовые токены по вызовам.
События funnel эмитируются из подтверждённых серверных операций через on_commit,
лог только event/conversation_id/occurred_at. Новых моделей/миграций/очередей нет.
Уточнения семантики событий/допуска и ограничения — docs/evaluation/README.md.

# Демо-чат — Sprint 3.5, 07.11.2026

HTML CRM: login_required → /accounts/login/ (Django LoginView с CSRF и безопасным next)
→ прежняя проверка роли manager/admin. DemoManager не получает доступ к Django Admin.
demo_server печатает случайный пароль тестового demo_manager; --keep-data сохраняет
существующую тестовую БД. Отдельная команда demo_manager обновляет только тестовую
учётную запись в фиксированной test_ai_sales_browser_demo, без миграций или сброса,
чтобы войти через существующий /api-auth/login/ на уже работающем старом сервере.

GET /demo/ → Django-шаблон + static/chat/demo.{js,css} → session/CSRF API start/messages.
Единый свободный диалог; карточки/выбор приходят из API, контакт — существующая HTML-форма.
JS выводит текст через textContent, хранит один pending payload в sessionStorage,
восстанавливает тот же request_id после reload/сети и опрашивает 202 без новых операций.
Сервер возвращает pending_request владельцу, читатели закрывают просроченные pending.
CSRF действует на анонимные POST, IP throttling — 20/60/30 в минуту для start/messages/contact.
CSP/frame-ancestors — allowlist; SameSite=Lax не ослабляется, cross-site iframe получает
понятный fallback отдельной вкладки. CORS/API-токены/postMessage не добавлены.
Демо-стенд demo_server создаёт отдельную синтетическую БД и loopback host iframe на :8001;
реальная модель включается только флагом --allow-network.
Новые таблицы не нужны. Проверки/ограничения и результаты — CURRENT_STATE.

# Передача обращения — Sprint 3.4, 07.11.2026

GET/POST /api/chat/<uuid>/contact/ — серверная HTML-форма с CSRF, доступ по
visitor_id сессии. Preview сохраняет токен и снимок черновика в Conversation.context;
submit проверяет согласие/версию/состав/актуальность и вызывает DemoCRMClient.
Создание и Conversation.lead в одной транзакции под select_for_update; внешней сети нет.
Lead.requirements содержит снимок истории, согласие и разделённые данные формы/диалога.
LLM доступа к этому обработчику не имеет. API snapshot возвращает contact_form.url/lead_id.

## Материалы 3.3а

Два минимальных public/project_policy-раздела в sources.json; individual project scope,
полуоткрытый интервал действия, весь раздел без embeddings. metadata.source_ids/sources
и названия в тексте ответа; источники остаются в trace, replay и истории. Реальная
модель проверяется командой materials_smoke отдельно от тестов сервиса.

# Архитектура AI Sales Platform

## Дополнение после Sprint 3.3 — 7 ноября 2026

HTTP prepare → run_dialog (сеть вне atomic) → LLMClient/Ollama native tools →
tools.execute (DRF strict schemas, server scope) → результат модели → HTTP finish.
Инструменты: search_apartments/get_apartment_details/get_complex_info/get_purchase_terms.
Контекст изменяет Django: preferences = hard filters, preferred = ranking, last_search =
серверный курсор. Плоский patch фильтров и совместимый required patch проходят одну схему;
неизвестные поля/область доступа отклоняются. Общий search_catalog сохранён, добавлены
building_id и min/max_floor. Поиск отдаёт 3 полных карточки в metadata и компактные факты модели.
Явный select_apartment проходит повторную проверку наличия, без создания заявки/брони.

Два явных atomic-этапа сохранены. Промежуточные read-only tools записываются autocommit
в metadata собственного visitor-сообщения; финальные trace/cards и context — при finish
после проверки незавершённой операции. До 3 LLM-вызовов/4 tools; схемы убираются после
успеха, correction round ограничен. Общий 4096 budget включает schemas/tool_calls;
pending = 3*timeout+30, session advisory lock остаётся на каждый сетевой вызов.

Материалы: явный JSON allowlist sources.json, только approved/public нужного проекта,
topic и действующие сроки; content inline, URL/файлы автоматически не загружаются.
Утверждённых материалов пока нет. История и restore возвращают фактические trace/cards,
контакты/legacy в модель не передаются. Итоги ниже про отсутствие tools относятся к 3.2а.

Срез рабочего дерева: 5 ноября 2026 года. Статусы и проверка — [CURRENT_STATE.md](CURRENT_STATE.md), решения — [DECISIONS.md](DECISIONS.md). Целевая архитектура отдельно обозначена ниже.

## Реализованные компоненты

Django-монолит с DRF, PostgreSQL, Django Admin и шаблонами CRM. Прямые зависимости в requirements.in: Django 6.1.2, DRF 3.18.3, psycopg 3.3.6, python-dotenv 1.2.4; полные версии в lock-файлах. Проверяемое окружение — Python 3.12. Конфигурация `config/settings.py` читает окружение и .env. Наличие db.sqlite3 не означает использование SQLite.

| Приложение | Модели и ответственность | Основные файлы |
|---|---|---|
| accounts | User(AbstractUser), роли manager/realtor/admin; default realtor | models.py, admin.py; собственного API нет |
| catalog | Developer → ResidentialComplex → ConstructionStage → Building → Section → Floor → Apartment | models.py, importer.py, search.py, serializers.py, views.py |
| chat | Conversation(UUID, visitor_id, status, context JSON, необязательная lead), Message(role, content, metadata) | views.py, services.py, serializers.py; llm/base.py, ollama.py, prompt.py; test_llm.py |
| leads | Contact с уникальным phone_normalized; Lead с квартирами, требованиями, бюджетом, ответственным и уникальным nullable idempotency_key и operation_fingerprint; LeadComment | services/base.py, services/demo.py, permissions.py, views.py, templates/leads |

Связи каталога защищены PROTECT. Внешние ID вложенных сущностей уникальны в пределах родителя; ResidentialComplex.external_id глобально уникален. Импорт дополнительно проверяет идентичность квартиры в пределах проекта и сохраняет PK при переносе этажа. Полей принадлежности пользователя застройщику или риелторской фиксации нет: общая многопользовательская изоляция ещё не реализована.

## HTTP-маршруты

Маршруты собраны в config/urls.py и urls.py приложений.

| Метод | Путь | Поведение |
|---|---|---|
| GET | /api/apartments/ | Публичный список; rooms, complex_id, floor, min/max_price, min/max_area |
| GET | /api/apartments/<int:pk>/ | Публичные детали только доступного актуального объекта |
| POST | /api/chat/start/ | Создание/повторное получение активного диалога текущей сессии |
| GET, POST | /api/chat/<uuid:conversation_id>/messages/ | История; POST сохраняет текст и результат по request_id; совместимые старые actions переводятся в free-контекст |
| GET | /api/leads/ и /api/leads/<int:pk>/ | Список и детали CRM, доступ активным manager/admin/superuser |
| PATCH | /api/leads/<int:pk>/status/ | Статус: менеджер/администратор/superuser |
| POST | /api/leads/<int:lead_id>/comments/ | Комментарий CRM |
| GET | /api/leads/crm/ | HTML-список; login_required и единая проверка роли |
| GET, POST | /api/leads/crm/<int:pk>/ | HTML-карточка, комментарий, изменение статуса по правам |
| — | /admin/, /api-auth/ | Django Admin и вход/выход DRF |

Отдельного HTTP API создания заявки нет. DemoCRMClient вызывается как Python-сервис и работает с этой же БД; внешняя CRM не подключена. Виджет чата и страницы кабинета риелтора отсутствуют. Глобальная DRF-пагинация не задана; поиск старого чата использует offset-страницы по 5.

## Каталог и Domoplaner

`import_domoplaner` читает настроенный приватный URL с таймаутом 30 секунд либо JSON-файл с обязательным временем наблюдения. Сеть и чтение выполняются до записи. `import_feed` валидирует полный выбранный проект, записывает его в atomic-транзакции, блокирует ЖК, отклоняет более старое наблюдение. Исчезнувшие квартиры получают source_present=False, не удаляются. Неожиданно пустой каталог требует --allow-empty; структурная проверка не доказывает логическую полноту ответа.

`search_catalog` используется API и `chat.services.search_apartments`. Сервер ограничивает CATALOG_COMPLEX_EXTERNAL_ID; тип 0, статус 0, цена > 0, source_present=True, время синхронизации не в будущем и не старше CATALOG_MAX_AGE_MINUTES (60 по умолчанию). Порядок price_rub,id. rooms=0 — студия, 1–3 исключают студии, 4 — 4+. API возвращает catalog_synced_at, параметры квартиры и ссылки на изображения. catalog_synced_at — время получения полного фида, не время изменения цены у поставщика.

## Текущий чат и целевая замена

После Sprint 3.1 visitor_id хранится в Django session; доступ проверяется по UUID и visitor_id. context.py создаёт version=1/free и переводит старые данные при обращении, сохраняя legacy. POST требует UUID request_id: ChatRequest хранит payload и снимок результата, уникальные в рамках диалога. Точный повтор возвращает прежний ответ, изменённый — 409. select_for_update защищает подготовку и финализацию операции; каждый из этих этапов атомарен, pending не допускает вторую операцию во время сети. Закрытые диалоги не принимают POST. Подсказки — строки; старое дерево удалено, actions совместимости преобразуются в текст/фильтры без анкеты. При выключенной LLM результат saved_not_processed. В 3.2 включённая LLM использует две короткие транзакции и pending-операцию; сеть вне транзакции (D22–D25). show_more сохраняет общий поиск и распознаёт пустую страницу по её размеру.

Целевая цепочка (LLMClient и сетевой этап реализованы в 3.2; инструменты и заявка ещё нет): HTTP → сохранение сообщения/защита повторов → единый контекст → LLMClient с ограниченной историей → разрешённые инструменты Django → фактический результат → ответ и карточки. Отдельное явное подтверждение и согласие → серверный сервис заявки → DemoCRMClient → связь с Conversation и история для менеджера. Сетевой вызов вне транзакции; права, актуальность, идемпотентность и согласие проверяет сервер.

## Инфраструктура и источники

scripts/check.py: Ruff → отдельная PostgreSQL в compose.checks.yaml → Django check → проверка миграций → тесты. Это Compose только для проверок, с localhost-портом 55432 и tmpfs. Production Compose, Nginx/HTTPS, очередь, Celery/Redis, pgvector и загрузчик базы знаний не реализованы. sources.json и control_cases.json — спецификации, а не runtime-контроль источников или результаты LLM-оценки.

Sprint 2: единые права API/HTML CRM, дополнительная проверка роли CRM-моделей Django Admin; DemoCRMClient проверяет выбор через available_apartments, хранит отпечаток канонической операции и обрабатывает конкурентные конфликты с полным откатом проигравшей записи. Семантика повторов — DECISIONS D15–D18.


## LLM — реализация 3.2а (7 ноября 2026)

Один LLMClient → OllamaAdapter → нативный /api/chat; OpenAI-путь удалён.
Ключ не требуется, сеть по умолчанию выключена. HTTP только при явном разрешении
и буквальном loopback IP; proxy и redirect исключены. Think=false, stream=false,
ноль tools-циклов, num_ctx=4096, num_predict=512. Общий бюджет включает UTF-8 байты
содержимого, запас шаблона/ролей и резерв ответа; подробная формула — README.
Минимальный числовой контекст и редактированная история исключают лишние контакты.

Две короткие транзакции до/после сети, pending/replay и защита позднего worker сохранены.
Session advisory lock PostgreSQL ограничивает модель одним вызовом между процессами,
без открытой транзакции во время сети; занятый слот → долговечная ошибка busy.
Прямое соединение обязательно (не transaction pooling). I/O timeout=60 с,
восстановление pending следующим POST после 150 с. Фонового watchdog/очереди нет.
Контактная форма пока отсутствует (3.6), при ошибке available=false.

Реальный синтетический smoke выполнен через APIClient и HTTP views Django в отдельной
PostgreSQL test_ai_sales_ollama_smoke: холодный/тёплый/длинный русский запрос,
проверка replay и фактических токенов. Отчёт docs/ollama_smoke_2026-11-07.json.
Это проверка локальной интеграции, не сквозного MVP, production или качества tools.
Рабочая БД не изменялась; новых миграций этап не требует.
