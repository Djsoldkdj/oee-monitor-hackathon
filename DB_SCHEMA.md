# Схема базы данных (`oee_data.db`)

Приложение использует локальную реляционную базу данных **SQLite** (`oee_data.db`), инициализируемую автоматически при старте сервера функцией `init_db()` в `app.py`.

## Архитектура хранения

Выбрана гибридная документно-реляционная схема в одной физической таблице `shifts`:
- **Реляционные колонки** (`uid`, `shift_id`, `source_folder`, `sort_order`, `updated_at`) обеспечивают быструю индексацию, сортировку, уникальность смен и upsert (`ON CONFLICT(uid) DO UPDATE`).
- **JSON-документ** (`payload_json`) атомарно хранит агрегированные метрики смены и все вложенные сущности, собранные из исходных CSV (`shifts.csv`, `states.csv`, `quality.csv`, `messages.csv`, `notes.csv`, `planned_breaks.csv`), включая результаты ИИ-анализа и ручные правки оператора (`manual_override`).

---

## 1. Физическая таблица SQLite: `shifts`

| Поле | Тип SQLite | Ограничения | Назначение |
| :--- | :--- | :--- | :--- |
| `uid` | `TEXT` | **PRIMARY KEY** | Уникальный составной идентификатор смены вида `"<source_folder>::<shift_id>"` (например, `basic/S01::S01`, `zip:jury.zip::S13`). |
| `shift_id` | `TEXT` | `NOT NULL` | Идентификатор смены из `shifts.csv` (`S01`–`S12` и загруженные смены). |
| `source_folder` | `TEXT` | `NOT NULL` | Источник набора данных (`basic/S01`, `advanced`, `jury/unseen` или `zip:<имя_архива>`). |
| `sort_order` | `INTEGER` | `NOT NULL` | Порядковый номер добавления смены (сохраняет стабильный порядок отображения в интерфейсе). |
| `payload_json` | `TEXT` | `NOT NULL` | Полный сериализованный JSON-объект смены: KPI OEE, интервалы состояний, остановки, сообщения контроллера, заметки мастера, категории и объяснения ИИ. |
| `updated_at` | `TEXT` | `NOT NULL` | Метка времени последнего обновления записи в формате ISO-8601 (`YYYY-MM-DDTHH:MM:SS`). |

---

## 2. Логическая структура документа `payload_json`

Внутри `shifts.payload_json` хранятся поля смены и вложенные коллекции, логически связанные с `shifts.uid` и `shifts.shift_id`:

### 2.1. Корневые поля смены (`shifts.csv` + `quality.csv` + расчёт `oee_engine.py`)
- **Идентификация:** `uid` (PK), `shift_id`, `machine_id`, `product`, `source_folder`, `scope`, `start`, `end`.
- **Нормативы и время:** `planned_min`, `run_min`, `confirmed_stop_min`, `unknown_min`, `ideal_cycle_s`, `active_cavities`, `theoretical_max`, внутренние `_planned_sec`, `_run_sec`.
- **Выпуск и качество:** `target_good`, `produced`, `good`, `rejected`, `underproduction`.
- **Метрики OEE:** `availability_pct`, `performance_pct`, `quality_pct`, `oee_pct`.
- **Сводка простоев:** `category_minutes` (`{"поломка": float, "ожидание сырья": float, "переналадка": float, "плановое обслуживание": float, "иное": float, "не определено": float}`).

### 2.2. Вложенная сущность `downtimes[]` (остановки из `states.csv` со `state = 'STOP'`)
| Поле | Тип | Ключ / Связь | Назначение |
| :--- | :--- | :--- | :--- |
| `record_id` | `string` | PK (в рамках смены) | Уникальный ID остановки (например, `S01-D0`). |
| `start`, `end` | `string` (ISO-8601) | — | Границы интервала остановки. |
| `duration_min` | `number` | — | Длительность остановки в минутах. |
| `category` | `string` | — | Текущая категория (`поломка`, `ожидание сырья`, `переналадка`, `плановое обслуживание`, `иное`, `не определено`). |
| `explanation` | `string` | — | Обоснование ИИ или локального классификатора с цитированием `record_id`. |
| `manual_override` | `boolean` | — | Признак ручного подтверждения мастером (защищает категорию от перезаписи ИИ). |
| `messages[]` | `array` | 1:N → `messages` | Сопоставленные сообщения контроллера в окне `[start - 180s, end]`. |
| `notes[]` | `array` | 1:N → `notes` | Перекрывающиеся заметки мастера (`note.start <= stop.end AND note.end >= stop.start`). |

### 2.3. Вложенные сущности `states[]`, `messages[]`, `notes[]`, `planned_breaks[]`
- **`states[]`** (`states.csv`): `record_id` (PK), `start`, `end`, `state` (`RUN` / `STOP` / `BREAK` / `NO_SIGNAL`), `duration_min`.
- **`messages[]`** (`messages.csv`): `record_id` (PK, например `S01-A0`), `machine_id`, `shift_id`, `time`, `message`.
- **`notes[]`** (`notes.csv`): `record_id` (PK, например `S01-N0`), `machine_id`, `shift_id`, `start`, `end`, `comment`.
- **`planned_breaks[]`** (`planned_breaks.csv`): `machine_id`, `shift_id`, `start`, `end`.

---

## 3. ER-диаграмма

```mermaid
erDiagram
    SHIFTS {
        TEXT uid PK "Составной ключ: source_folder::shift_id"
        TEXT shift_id "ID смены (S01..S12)"
        TEXT source_folder "Источник: basic/S01, advanced, jury/unseen, zip"
        INTEGER sort_order "Порядок отображения"
        TEXT payload_json "JSON-документ с KPI и вложенными массивами"
        TEXT updated_at "ISO-8601 время обновления"
    }

    STATES {
        TEXT record_id PK "ID интервала состояния (S01-R0, S01-D0, S01-B)"
        TEXT shift_uid FK "Связь с SHIFTS.uid (внутри payload_json.states)"
        TEXT state "RUN | STOP | BREAK | NO_SIGNAL"
        TEXT start "Начало интервала (ISO-8601)"
        TEXT end "Конец интервала (ISO-8601)"
        REAL duration_min "Длительность в минутах"
    }

    DOWNTIMES {
        TEXT record_id PK "ID остановки (S01-D0)"
        TEXT shift_uid FK "Связь с SHIFTS.uid (внутри payload_json.downtimes)"
        TEXT start "Начало остановки"
        TEXT end "Конец остановки"
        REAL duration_min "Длительность, мин"
        TEXT category "Категория простоя"
        TEXT explanation "Объяснение ИИ с цитированием record_id"
        BOOLEAN manual_override "Подтверждено мастером"
    }

    MESSAGES {
        TEXT record_id PK "ID сообщения контроллера (S01-A0)"
        TEXT downtime_record_id FK "Сопоставлено с DOWNTIMES.record_id"
        TEXT time "Момент события (ISO-8601)"
        TEXT message "Текст сообщения контроллера"
    }

    NOTES {
        TEXT record_id PK "ID заметки мастера (S01-N0)"
        TEXT downtime_record_id FK "Перекрытие с DOWNTIMES.record_id"
        TEXT start "Начало наблюдения"
        TEXT end "Конец наблюдения"
        TEXT comment "Комментарий мастера"
    }

    PLANNED_BREAKS {
        TEXT shift_uid FK "Связь с SHIFTS.uid (внутри payload_json.planned_breaks)"
        TEXT machine_id "ID станка (TPA-01 / TPA-02)"
        TEXT start "Начало перерыва"
        TEXT end "Конец перерыва"
    }

    SHIFTS ||--o{ STATES : "содержит в payload_json"
    SHIFTS ||--o{ DOWNTIMES : "содержит в payload_json"
    SHIFTS ||--o{ PLANNED_BREAKS : "содержит в payload_json"
    DOWNTIMES ||--o{ MESSAGES : "сопоставляет по окну времени"
    DOWNTIMES ||--o{ NOTES : "сопоставляет по перекрытию"
```

---

## 4. Жизненный цикл данных

1. **Первый запуск (`initialize_store`):** создаётся файл `oee_data.db` и таблица `shifts`. Если таблица пуста, выполняется автозагрузка базовых папок (`basic/S01`, `advanced`, `jury/unseen`) с немедленной записью в SQLite.
2. **Повторные запуски:** смены читаются напрямую из `oee_data.db` (`ORDER BY sort_order ASC, uid ASC`), сохраняя все ручные правки и ранее загруженные ZIP-архивы.
3. **Загрузка ZIP (`POST /api/upload-zip`):** распакованные смены добавляются в `SHIFTS_STORE` и сохраняются в `shifts` через `save_shift_to_db()`.
4. **ИИ-анализ и ручная верификация (`POST /api/analyze-downtime`, `POST /api/update-category`):** пересчёт `recalculate_shift_metrics()` и немедленный `INSERT ... ON CONFLICT(uid) DO UPDATE` в `oee_data.db`.
