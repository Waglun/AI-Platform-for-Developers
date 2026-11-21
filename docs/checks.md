# Первоначальные проверки окружения — 5 ноября 2026

Исторический отчёт до Sprint 1. Актуальные изменения/проверки каталога и lock-файлы: docs/sprint1.md и README.md.

Единая команда из корня проекта:

```powershell
.venv/Scripts/python.exe scripts/check.py
```

Проверено на текущем компьютере:

- Ruff 0.17.3: стандартные правила `E4`, `E7`, `E9`, `F` проходят.
- Docker Desktop: Linux-контейнер PostgreSQL 17.6 запущен и healthy.
- Django system checks: ошибок нет.
- `makemigrations --check --dry-run`: изменений нет.
- 3 инфраструктурных теста на PostgreSQL проходят: база/роль и применение всех
  миграций, JSON-поиск и связь сообщений, уникальность и откат savepoint.
- Повторный полный запуск с сохранённой тестовой БД проходит.
- `pip check`: конфликтов установленных зависимостей не обнаружено.

Рабочая БД не изменялась. Используются только отдельный контейнер
`ai-sales-checks-postgres-1`, порт 55432 и тестовые учётные данные.
Тестовая БД сохраняется между запусками, но tmpfs контейнера очищается при его
остановке. Проверки сценариев покупателя, ролей, импорта и конкурентных запросов
пока не реализованы этим этапом.

Файлы этого этапа:

- `requirements.in`, `requirements-dev.in` — версии прямых зависимостей и Ruff.
- `pyproject.toml`, `.gitignore` — правила Ruff и исключение его кэша.
- `compose.checks.yaml`, `config/settings_checks.py` — отдельная PostgreSQL.
- `scripts/check.py` — единая последовательность проверок.
- `config/test_postgresql.py` — инфраструктурные тесты БД.
- `README.md`, `docs/checks.md` — запуск и результаты.
- `apps/accounts/tests.py`, `apps/accounts/views.py`, `apps/catalog/tests.py`,
  `apps/chat/tests.py`, `apps/leads/tests.py` — удалены неиспользуемые импорты
  шаблонных файлов.
- `apps/chat/services.py` — удалён только неиспользуемый импорт `Conversation`;
  существующие пользовательские изменения логики сохранены.

Начальная установка: `.venv/Scripts/python.exe -m pip install -r requirements-dev.in`.
Полный lock-файл транзитивных зависимостей не создавался. Схема моделей не менялась,
новые миграции не понадобились. Полная инструкция находится в README.md.
