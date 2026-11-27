# Smart Tasks API

A Django REST Framework API where you type a task in plain English, for example
*"Remind me to pay rent on the 1st of every month"*, and get a structured task back.

- CRUD for tasks, with strict validation and **one error shape** for every 4xx/5xx
- `POST /api/tasks/from-text/`: natural-language task creation behind a swappable
  `parse_task_text()` function (rule-based now, Groq or Claude via `TASK_PARSER=llm`)
- Subtasks, plus `POST /api/tasks/{id}/breakdown/` to split a task automatically
- `Idempotency-Key` support, so a client retry never creates a duplicate
- Filtering, search, ordering, and pagination that all work in one request
- 46 automated tests, a 48-request Postman collection, and `openapi.yaml`

```
config/            Django project (settings, urls)
tasks/
  models.py        Task (self-FK parent, related_name="subtasks", CASCADE)
  serializers.py   TaskSerializer + strict field types
  views.py         TaskViewSet (CRUD overrides, from-text, subtasks, breakdown)
  ai.py            parse_task_text, break_down_task, optional LLM parser
  errors.py        error_response(), serializer-errors → details, exception handler
  idempotency.py   in-memory Idempotency-Key store (@idempotent decorator)
  filters.py       FilterSet, priority-aware ordering, pagination
  tests/           API + parser tests
postman/           Postman collection (run in order)
docs/TESTING.md    AI checklist, what it missed, what changed
openapi.yaml       Hand-written OpenAPI 3 spec
```

## Setup

Requires Python 3.12+ and Docker.

```bash
# 1. Virtual environment and dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Postgres in Docker (mapped to host port 5433 so it doesn't clash with a local Postgres)
docker compose up -d

# 3. Create tables
python manage.py migrate

# 4. Run
python manage.py runserver          # http://127.0.0.1:8000/api/tasks/

# Tests (creates and drops a throwaway test database)
python manage.py test tasks
```

Database settings come from environment variables with these defaults:
`DB_NAME=tasks DB_USER=tasks DB_PASSWORD=tasks DB_HOST=localhost DB_PORT=5433`.
Connect your DB client to `localhost:5433`, database `tasks`, user/password `tasks`/`tasks`.
The table is `tasks_task`.

### Optional: the LLM parser

The default parser is rule-based and needs nothing extra. To use an LLM, create `.env`
in the project root (it is git-ignored; never commit a key). `settings.py` loads it
automatically and reads the key with `os.environ.get("LLM_API_KEY")`:

```bash
cp .env.example .env
# then edit .env:
TASK_PARSER=llm
LLM_API_KEY=gsk_...          # Groq key (default model: openai/gpt-oss-120b)
# or LLM_API_KEY=sk-ant-...  # Anthropic key (default model: claude-opus-5-5; pip install anthropic)
```

The provider is picked from the key prefix. Override it with `LLM_PROVIDER=groq|anthropic`
and the model with `LLM_MODEL=...`. If `TASK_PARSER=llm` and `LLM_API_KEY` is missing,
`/from-text/` returns **503 `AI_UNAVAILABLE`** instead of crashing. The test suite always
uses the rule-based parser, so running tests never calls the LLM.

Outside local development, also set `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=false` and
`DJANGO_ALLOWED_HOSTS`.

## The swappable parser

`tasks/ai.py`:

```python
def parse_task_text(text: str, today: datetime.date) -> dict:
    """Returns:
    {
      "title":       str,                     # required, non-empty
      "description": str,                     # required, non-empty
      "due_date":    "YYYY-MM-DD" | None,
      "recurrence":  "daily" | "weekly" | "monthly" | "yearly" | None,
      "priority":    "low" | "medium" | "high"   # optional
    }
    May raise any exception."""

def break_down_task(task: Task) -> list[dict]:
    """Returns a list of dicts with the same keys, one per subtask."""
```

Any function with the same signature can replace either one. `parse_task_text_llm`
(same signature, calls Groq or Claude and asks for JSON) is the drop-in example; `get_task_parser()`
picks one based on `TASK_PARSER`.

**Never trust the output.** Whatever the parser returns goes through `TaskSerializer`,
exactly like user input. If it fails validation (empty title, wrong type, impossible date,
unknown fields, not a dict), the API returns **502 `AI_OUTPUT_INVALID`** and saves nothing.
If the parser raises, the API returns **502 `AI_PARSER_FAILED`**.

The rule-based parser understands: `today`, `tomorrow`, `day after tomorrow`, `next week`,
`next month`, `in N days/weeks`, weekday names (`friday`, `next friday`), `December 20th`,
`15 March`, ISO dates, ordinals (`the 15th`), recurrence (`every day/week/month/year`,
`daily`, `every monday`, `on the 1st of every month`), and priority words (`urgent`, `asap`,
`important` → high; `low priority`, `no rush`, `someday` → low).

Breakdown splits the title on commas, `and`, `then`, `;` and `&`
(*"Buy milk, eggs and bread"* → 3 subtasks). A title that can't be split gets a 3-step
template chosen by keyword (plan / write / buy / pay / default). Subtasks inherit the
parent's priority and due date.

## Error shape

Every error, from any endpoint and for any reason (validation, 404, bad JSON, 405,
bad filter value, idempotency conflict, parser failure), looks like this:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Validation failed",
    "details": [{ "field": "title", "issue": "must not be empty" }]
  }
}
```

| Status | `code` | When |
|---|---|---|
| 400 | `VALIDATION_ERROR` | Invalid body, query parameter, or Idempotency-Key |
| 400 | `INVALID_JSON` | Body is not valid JSON |
| 400 | `INVALID_OPERATION` | Adding subtasks to (or breaking down) a task that is itself a subtask |
| 404 | `NOT_FOUND` | Unknown or non-numeric task id; page out of range |
| 405 | `METHOD_NOT_ALLOWED` | e.g. `DELETE /api/tasks/` |
| 422 | `IDEMPOTENCY_KEY_REUSED` | Same key, different body or endpoint |
| 502 | `AI_OUTPUT_INVALID` | Parser/breakdown output failed validation |
| 502 | `AI_PARSER_FAILED` | Parser/breakdown raised an exception |
| 503 | `AI_UNAVAILABLE` | `TASK_PARSER=llm` without `LLM_API_KEY` |

Validation rules: `title` and `description` must be non-empty strings (whitespace counts
as empty); `completed` must be a JSON boolean (`"yes"`, `1`, `"true"` are rejected);
`due_date` must be a real `YYYY-MM-DD` date (`2026-02-30` and `2026-1-5` are rejected);
`priority` must be `low`, `medium` or `high`; unknown fields are rejected; `parent` can't be
set directly. Read-only fields (`id`, `created_at`...) are ignored, so you can GET a task and
PUT it back.

## Endpoints

Base URL: `http://127.0.0.1:8000/api`. All examples are real responses from this server.

### `POST /tasks/`: create a task

```bash
curl -X POST http://127.0.0.1:8000/api/tasks/ \
  -H 'Content-Type: application/json' \
  -d '{"title":"Plan trip and book hotel","description":"Lisbon in spring","priority":"high","due_date":"2027-03-01"}'
```

`201 Created`

```json
{
  "id": 2,
  "title": "Plan trip and book hotel",
  "description": "Lisbon in spring",
  "completed": false,
  "due_date": "2027-03-01",
  "priority": "high",
  "recurrence": null,
  "parent": null,
  "subtask_count": 0,
  "created_at": "2026-11-27T11:23:18.029731Z",
  "updated_at": "2026-11-27T11:23:18.029737Z"
}
```

Fields: `title`*, `description`*, `completed` (default `false`), `due_date`,
`priority` (default `medium`), `recurrence` (`daily|weekly|monthly|yearly|null`).
Accepts an optional `Idempotency-Key` header.

#### Validation error example

```bash
curl -X POST http://127.0.0.1:8000/api/tasks/ -H 'Content-Type: application/json' \
  -d '{"title":"","description":"x","due_date":"2026-02-30","priority":"urgent","completed":"yes"}'
```

`400 Bad Request`

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Validation failed",
    "details": [
      { "field": "title", "issue": "must not be empty" },
      { "field": "completed", "issue": "must be a boolean (true or false)" },
      { "field": "due_date", "issue": "must be a real date in YYYY-MM-DD format" },
      { "field": "priority", "issue": "must be one of: low, medium, high" }
    ]
  }
}
```

### `GET /tasks/`: list, filter, search, order, paginate

| Parameter | Example | Meaning |
|---|---|---|
| `completed` | `false` | |
| `priority` | `high` | |
| `recurrence` | `monthly` | |
| `due_date` / `due_after` / `due_before` | `2026-12-01` | exact / `>=` / `<=` |
| `parent` | `2` | subtasks of task 2 |
| `is_subtask` | `false` | top-level tasks only |
| `search` | `rent` | case-insensitive, title + description |
| `ordering` | `-priority,due_date` | `due_date`, `priority` (low < medium < high), `created_at`, `updated_at`, `title`, `id`; `-` = descending; unknown field → 400 |
| `page` / `page_size` | `1` / `5` | default 10, max 100 |

All of them combine in one request:

```bash
curl 'http://127.0.0.1:8000/api/tasks/?is_subtask=false&completed=false&search=pay&ordering=-priority&page_size=5&page=1'
```

`200 OK`

```json
{
  "count": 1,
  "next": null,
  "previous": null,
  "results": [
    {
      "id": 1,
      "title": "Pay rent",
      "description": "Remind me to pay rent on the 1st of every month",
      "completed": false,
      "due_date": "2026-12-01",
      "priority": "medium",
      "recurrence": "monthly",
      "parent": null,
      "subtask_count": 0,
      "created_at": "2026-11-27T11:23:17.974707Z",
      "updated_at": "2026-11-27T11:23:17.974716Z"
    }
  ]
}
```

### `GET /tasks/{id}/`: retrieve a task

`200` with the task, or `404`:

```json
{ "error": { "code": "NOT_FOUND", "message": "Task not found",
             "details": [{ "field": "id", "issue": "no task with id 999" }] } }
```

### `PUT /tasks/{id}/` and `PATCH /tasks/{id}/`: update

```bash
curl -X PATCH http://127.0.0.1:8000/api/tasks/1/ -H 'Content-Type: application/json' -d '{"completed": true}'
```

`200` with the updated task. PUT requires `title` and `description`; PATCH accepts any
subset. Same validation as create; `404` for unknown ids.

### `DELETE /tasks/{id}/`: delete

`204 No Content`. **Deletes the task's subtasks too** (`on_delete=CASCADE`). To verify in your DB client:

```sql
select id, title, parent_id from tasks_task order by id;   -- before: 2, 3 (parent 2), 4 (parent 2)
-- DELETE /api/tasks/2/
select id, title, parent_id from tasks_task order by id;   -- after: 2, 3 and 4 are gone
```

### `POST /tasks/from-text/`: create from plain English (AI)

```bash
curl -X POST http://127.0.0.1:8000/api/tasks/from-text/ \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: rent-1' \
  -d '{"text":"Remind me to pay rent on the 1st of every month"}'
```

`201 Created` (run on 2026-11-27)

```json
{
  "id": 1,
  "title": "Pay rent",
  "description": "Remind me to pay rent on the 1st of every month",
  "completed": false,
  "due_date": "2026-12-01",
  "priority": "medium",
  "recurrence": "monthly",
  "parent": null,
  "subtask_count": 0,
  "created_at": "2026-11-27T11:23:17.974707Z",
  "updated_at": "2026-11-27T11:23:17.974716Z"
}
```

Bad parser output, e.g. `{"text": "tomorrow"}`, leaves no title:

`502 Bad Gateway`

```json
{
  "error": {
    "code": "AI_OUTPUT_INVALID",
    "message": "The task parser returned data that failed validation; nothing was saved",
    "details": [{ "field": "title", "issue": "must not be empty" }]
  }
}
```

Empty or missing `text` is the client's fault: `400 VALIDATION_ERROR`.

### `POST /tasks/{id}/subtasks/` and `GET /tasks/{id}/subtasks/`

```bash
curl -X POST http://127.0.0.1:8000/api/tasks/2/subtasks/ -H 'Content-Type: application/json' \
  -d '{"title":"Compare flights","description":"TAP vs easyJet"}'
```

`201 Created` with the new task (`"parent": 2`). `GET` returns a paginated list and accepts
the same filters as `/tasks/`. A subtask cannot have subtasks:

```bash
curl -X POST http://127.0.0.1:8000/api/tasks/3/subtasks/ -H 'Content-Type: application/json' \
  -d '{"title":"x","description":"y"}'
```

`400 Bad Request`

```json
{
  "error": {
    "code": "INVALID_OPERATION",
    "message": "A subtask cannot have subtasks of its own",
    "details": [{ "field": "id", "issue": "task 3 is a subtask of task 2" }]
  }
}
```

### `POST /tasks/{id}/breakdown/`: split into subtasks (AI)

No body needed.

```bash
curl -X POST http://127.0.0.1:8000/api/tasks/2/breakdown/ -H 'Idempotency-Key: bd-2'
```

`201 Created`

```json
{
  "parent": 2,
  "subtasks": [
    {
      "id": 3, "title": "Plan trip",
      "description": "Step 1 of 2 for task #2: Plan trip and book hotel",
      "completed": false, "due_date": "2027-03-01", "priority": "high",
      "recurrence": null, "parent": 2, "subtask_count": 0,
      "created_at": "2026-11-27T11:23:18.052658Z", "updated_at": "2026-11-27T11:23:18.052663Z"
    },
    {
      "id": 4, "title": "Book hotel",
      "description": "Step 2 of 2 for task #2: Plan trip and book hotel",
      "completed": false, "due_date": "2027-03-01", "priority": "high",
      "recurrence": null, "parent": 2, "subtask_count": 0,
      "created_at": "2026-11-27T11:23:18.053465Z", "updated_at": "2026-11-27T11:23:18.053469Z"
    }
  ]
}
```

All items are validated before anything is saved, and the save runs in one transaction.
If any item is invalid: `502 AI_OUTPUT_INVALID` with fields like `subtasks[1].title`,
and nothing is saved. Breaking down a subtask: `400 INVALID_OPERATION`.

## Idempotency

Supported on `POST /tasks/`, `/tasks/from-text/`, `/tasks/{id}/breakdown/` and
`/tasks/{id}/subtasks/`.

| Request | Result |
|---|---|
| No `Idempotency-Key` | Runs normally |
| New key | Runs; a 2xx response is stored under the key |
| Same key, same body and endpoint | Stored response returned with header `Idempotent-Replayed: true`. Nothing is created and the parser is **not** called again |
| Same key, different body or endpoint | `422 IDEMPOTENCY_KEY_REUSED` |
| Same key after a 4xx/5xx | Runs again (failures aren't stored, so the client can fix the input and retry) |

Same key, different body:

```json
{
  "error": {
    "code": "IDEMPOTENCY_KEY_REUSED",
    "message": "Idempotency-Key was already used with a different request body",
    "details": [{ "field": "Idempotency-Key", "issue": "reuse the key only to retry the exact same request" }]
  }
}
```

**Proof:** send the `from-text` request above twice with `Idempotency-Key: rent-1`. Both
return `201` with `"id": 1`; the second has `Idempotent-Replayed: true`. In the DB client:

```sql
select count(*) from tasks_task where title = 'Pay rent';   -- 1
```

The store is a module-level dict guarded by a per-key lock. It is lost on restart and is
not shared between worker processes; production would use Redis or a table with expiry.

## Testing

- `python manage.py test tasks`: 46 tests covering CRUD, every validation rule, the error
  shape on every error path, parser output (including bad output via `mock.patch`), 502/503,
  subtasks, nesting, cascade, breakdown atomicity, idempotency, and combined list queries.
- `postman/smart-tasks.postman_collection.json`: import into Postman (or Echo API) and run
  in order with the Collection Runner. `baseUrl` defaults to `http://127.0.0.1:8000`.
- `.vscode/launch.json`: "Django: runserver (debug)". Put breakpoints in `tasks/ai.py` to
  inspect parser and breakdown output.

### What the AI-generated checklist missed

The first AI checklist covered the happy paths plus "empty title" and "bad priority". It
missed: impossible and malformed dates; non-boolean `completed` (DRF accepts `"yes"`);
non-string titles; typo fields being silently ignored; 404s on PUT/PATCH/DELETE and on the
custom actions; bad parser output and parser exceptions; the missing-key 503; subtask of a
subtask; a single bad breakdown item leaving partial saves; same idempotency key with a
different body or endpoint; retrying after a failed request; parser re-run on replay; and
alphabetical (wrong) priority ordering.

What changed as a result: strict field types, unknown-field rejection, a global exception
handler so DRF's own errors use our shape, validate-all-then-save-atomically in breakdown,
a request fingerprint that includes method and path, a per-key lock, and semantic
priority ordering. The full table is in [docs/TESTING.md](docs/TESTING.md), along with how
to simulate bad model output by temporarily making `parse_task_text` return an empty title.
