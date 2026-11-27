# Testing notes

## How it was tested

1. **AI-generated checklist.** An AI assistant was asked: *"Generate a test checklist
   and Postman requests for a Django REST task API with CRUD, a /from-text/ endpoint,
   subtasks, a /breakdown/ endpoint, Idempotency-Key support, and filtering/pagination."*
2. **Ran every request** against `runserver` + Docker Postgres.
3. **Debugger.** Breakpoints in `tasks/ai.py` (`parse_task_text`, `break_down_task`) and in
   `TaskViewSet.from_text` / `breakdown`, using the *Django: runserver (debug)* config in
   `.vscode/launch.json`. Inspected `parsed`, `serializer.errors`, and `items`.
4. **Critiqued the checklist**, added the missing cases, and saved the result as
   `postman/smart-tasks.postman_collection.json` (48 requests, run in order). The same
   cases are automated in `tasks/tests/` (46 tests).

## The AI checklist (first version)

| # | Check |
|---|-------|
| 1 | POST /api/tasks/ with valid data → 201 |
| 2 | GET /api/tasks/ → 200, list |
| 3 | GET /api/tasks/{id}/ → 200 |
| 4 | PUT and PATCH /api/tasks/{id}/ → 200 |
| 5 | DELETE /api/tasks/{id}/ → 204 |
| 6 | POST with empty title → 400 |
| 7 | POST with priority "urgent" → 400 |
| 8 | POST /from-text/ "Remind me to pay rent on the 1st of every month" → 201 |
| 9 | POST /{id}/subtasks/ → 201, GET lists it |
| 10 | POST /{id}/breakdown/ → 201 |
| 11 | Same Idempotency-Key twice → same response |
| 12 | `?priority=high&search=rent&ordering=due_date&page=1` → 200 |

## What it missed, and what changed

| Missed case | What we found | Change |
|---|---|---|
| Impossible dates (`2026-02-30`, `2026-1-5`) | `2026-1-5` was accepted by a lenient date parser | Custom `StrictDateField`: `strptime` + round-trip check |
| `completed: "yes"` / `1` / `"true"` | DRF's `BooleanField` accepts all of these | `StrictBooleanField` accepts only JSON `true`/`false` |
| `title: 123` | `CharField` silently stores `"123"` | `NonEmptyCharField` rejects non-strings |
| Whitespace-only title | Must count as empty | `trim_whitespace` + `must not be empty` message |
| Typo fields (`"titel"`) | Silently ignored → task created without the intended title | Unknown fields → 400 |
| Malformed JSON, 405, bad filter values, page out of range | DRF's default error bodies don't match our shape | Global `custom_exception_handler` converts them all |
| Unknown and non-numeric IDs on GET/PUT/PATCH/DELETE and on subtask/breakdown actions | Only GET was checked | 404 in error shape everywhere |
| Bad parser output (empty title, wrong type, impossible date, extra fields, not a dict) | Never tested: rule parser "always works" | Parser output goes through `TaskSerializer`; 502 `AI_OUTPUT_INVALID`, nothing saved |
| Parser raises | Would have been a 500 | Caught → 502 `AI_PARSER_FAILED` |
| LLM selected but no key | Would have crashed on import/auth | 503 `AI_UNAVAILABLE` |
| Subtask of a subtask (create **and** breakdown) | Not in checklist | 400 `INVALID_OPERATION` |
| One bad breakdown item | Could have saved the good items | Validate all first, then save inside `transaction.atomic()` |
| Same key, **different** body | Not in checklist | 422 `IDEMPOTENCY_KEY_REUSED` |
| Same key on a **different endpoint** | Would have replayed the wrong response | Fingerprint includes method + path |
| Retry after a failed request with the same key | Must be allowed | Only 2xx responses are stored |
| Parser called again on replay | Not checked | Test asserts `parse_task_text` is called once |
| Two concurrent retries with one key | Race could create two rows | Per-key lock |
| `?ordering=priority` | Sorted alphabetically (high, low, medium) | Annotated `priority_rank` (low < medium < high) |
| `?ordering=unknownfield` | Silently ignored by DRF | 400 |
| Unstable pagination with equal sort keys | Rows could repeat across pages | `id` always added as final tie-breaker |
| Cascade delete | Not checked | Postman + test: delete parent, subtask GET → 404 |

## Simulating bad model output without an LLM

Temporarily change the end of `parse_task_text` in `tasks/ai.py`:

```python
    return {"title": "", "description": original, "due_date": None, "recurrence": None}
```

Then `POST /api/tasks/from-text/ {"text": "Call mom tomorrow"}` returns **502
AI_OUTPUT_INVALID** with `{"field": "title", "issue": "must not be empty"}`, and
`select count(*) from tasks_task;` is unchanged. Revert the change afterwards.
(The test `test_bad_parser_output_is_502_and_saves_nothing` does the same with `mock.patch`.)
You can also see it without editing code: the text `"tomorrow"` leaves the parser no title.
