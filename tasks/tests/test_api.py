import datetime
from unittest import mock

from django.test import override_settings
from rest_framework.test import APITestCase

from tasks.idempotency import clear_store
from tasks.models import Task

URL = "/api/tasks/"


@override_settings(TASK_PARSER="rules")  # tests never call a real LLM, whatever .env says
class Base(APITestCase):
    def setUp(self):
        clear_store()

    def make(self, **kw):
        data = {"title": "Write report", "description": "Q4 report"} | kw
        return Task.objects.create(**data)

    def assertErrorShape(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        body = response.json()
        self.assertEqual(set(body), {"error"})
        self.assertEqual(set(body["error"]), {"code", "message", "details"})
        self.assertIsInstance(body["error"]["code"], str)
        self.assertIsInstance(body["error"]["message"], str)
        self.assertIsInstance(body["error"]["details"], list)
        self.assertEqual(body["error"]["code"], code)
        return body["error"]

    def issues(self, error):
        return {d["field"]: d["issue"] for d in error["details"]}


class CrudTests(Base):
    def test_create_list_retrieve_update_delete(self):
        r = self.client.post(URL, {"title": "A", "description": "B", "due_date": "2026-12-01",
                                   "priority": "high"}, format="json")
        self.assertEqual(r.status_code, 201)
        task_id = r.json()["id"]
        self.assertEqual(r.json()["completed"], False)
        self.assertEqual(self.client.get(URL).json()["count"], 1)
        self.assertEqual(self.client.get(f"{URL}{task_id}/").json()["title"], "A")
        r = self.client.put(f"{URL}{task_id}/", {"title": "A2", "description": "B2"}, format="json")
        self.assertEqual(r.json()["title"], "A2")
        r = self.client.patch(f"{URL}{task_id}/", {"completed": True}, format="json")
        self.assertTrue(r.json()["completed"])
        self.assertEqual(self.client.delete(f"{URL}{task_id}/").status_code, 204)
        self.assertFalse(Task.objects.exists())

    def test_404_shape_on_retrieve_update_delete(self):
        for method in ("get", "put", "patch", "delete"):
            r = getattr(self.client, method)(f"{URL}9999/", {}, format="json")
            self.assertErrorShape(r, 404, "NOT_FOUND")

    def test_non_numeric_id_is_404(self):
        self.assertErrorShape(self.client.get(f"{URL}abc/"), 404, "NOT_FOUND")

    def test_get_then_put_back_is_accepted(self):
        task = self.make()
        body = self.client.get(f"{URL}{task.id}/").json()
        body.pop("parent")
        self.assertEqual(self.client.put(f"{URL}{task.id}/", body, format="json").status_code, 200)


class ValidationTests(Base):
    def post(self, **kw):
        return self.client.post(URL, {"title": "T", "description": "D"} | kw, format="json")

    def test_empty_and_whitespace_title_and_description(self):
        for value in ("", "   "):
            err = self.assertErrorShape(self.post(title=value, description=value), 400, "VALIDATION_ERROR")
            self.assertEqual(self.issues(err), {"title": "must not be empty",
                                                "description": "must not be empty"})

    def test_missing_fields(self):
        err = self.assertErrorShape(self.client.post(URL, {}, format="json"), 400, "VALIDATION_ERROR")
        self.assertEqual(set(self.issues(err)), {"title", "description"})

    def test_title_wrong_type(self):
        err = self.assertErrorShape(self.post(title=123), 400, "VALIDATION_ERROR")
        self.assertIn("title", self.issues(err))

    def test_completed_must_be_boolean(self):
        for value in ("yes", "true", 1, None):
            err = self.assertErrorShape(self.post(completed=value), 400, "VALIDATION_ERROR")
            self.assertIn("completed", self.issues(err))

    def test_impossible_and_malformed_dates(self):
        for value in ("2026-02-30", "2026-13-01", "01-12-2026", "2026-1-5", "tomorrow", 20261201):
            err = self.assertErrorShape(self.post(due_date=value), 400, "VALIDATION_ERROR")
            self.assertIn("due_date", self.issues(err))

    def test_leap_day_and_null_date_ok(self):
        self.assertEqual(self.post(due_date="2028-02-29").status_code, 201)
        self.assertEqual(self.post(due_date=None).status_code, 201)

    def test_priority_choices(self):
        err = self.assertErrorShape(self.post(priority="urgent"), 400, "VALIDATION_ERROR")
        self.assertEqual(self.issues(err)["priority"], "must be one of: low, medium, high")

    def test_unknown_and_parent_fields_rejected(self):
        err = self.assertErrorShape(self.post(titel="x", parent=1), 400, "VALIDATION_ERROR")
        self.assertEqual(set(self.issues(err)), {"titel", "parent"})

    def test_body_not_object(self):
        r = self.client.post(URL, [1, 2], format="json")
        self.assertErrorShape(r, 400, "VALIDATION_ERROR")

    def test_malformed_json(self):
        r = self.client.post(URL, "{bad json", content_type="application/json")
        self.assertErrorShape(r, 400, "INVALID_JSON")

    def test_update_validates_too(self):
        task = self.make()
        r = self.client.patch(f"{URL}{task.id}/", {"due_date": "2026-02-30"}, format="json")
        self.assertErrorShape(r, 400, "VALIDATION_ERROR")
        task.refresh_from_db()
        self.assertIsNone(task.due_date)


class FromTextTests(Base):
    FROM = URL + "from-text/"

    def test_rent_example(self):
        with mock.patch("tasks.views.timezone.localdate", return_value=datetime.date(2026, 11, 27)):
            r = self.client.post(self.FROM, {"text": "Remind me to pay rent on the 1st of every month"},
                                 format="json")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual((body["title"], body["due_date"], body["recurrence"]),
                         ("Pay rent", "2026-12-01", "monthly"))

    def test_empty_or_missing_text_is_400(self):
        for payload in ({}, {"text": ""}, {"text": "  "}, {"text": 5}):
            self.assertErrorShape(self.client.post(self.FROM, payload, format="json"),
                                  400, "VALIDATION_ERROR")
        self.assertFalse(Task.objects.exists())

    def test_bad_parser_output_is_502_and_saves_nothing(self):
        bad_outputs = [
            {"title": "", "description": "x", "due_date": None, "recurrence": None},
            {"title": 42, "description": "x"},
            {"title": "ok", "description": "x", "due_date": "2026-02-30"},
            {"title": "ok", "description": "x", "priority": "urgent"},
            {"title": "ok", "description": "x", "completed": True, "parent": 1},
            ["not", "a", "dict"],
            None,
        ]
        for output in bad_outputs:
            with mock.patch("tasks.ai.parse_task_text", return_value=output):
                r = self.client.post(self.FROM, {"text": "anything"}, format="json")
            self.assertErrorShape(r, 502, "AI_OUTPUT_INVALID")
        self.assertFalse(Task.objects.exists())

    def test_text_with_only_a_date_gives_502(self):
        r = self.client.post(self.FROM, {"text": "tomorrow"}, format="json")
        err = self.assertErrorShape(r, 502, "AI_OUTPUT_INVALID")
        self.assertEqual(self.issues(err)["title"], "must not be empty")

    def test_parser_exception_is_502(self):
        with mock.patch("tasks.ai.parse_task_text", side_effect=RuntimeError("boom")), \
                self.assertLogs("tasks.views", "ERROR"):
            r = self.client.post(self.FROM, {"text": "anything"}, format="json")
        self.assertErrorShape(r, 502, "AI_PARSER_FAILED")
        self.assertFalse(Task.objects.exists())

    def test_llm_without_key_is_503(self):
        with self.settings(TASK_PARSER="llm", LLM_API_KEY=None):
            r = self.client.post(self.FROM, {"text": "Call mom tomorrow"}, format="json")
        self.assertErrorShape(r, 503, "AI_UNAVAILABLE")
        self.assertFalse(Task.objects.exists())


class SubtaskTests(Base):
    def test_create_and_list_subtasks(self):
        parent = self.make()
        r = self.client.post(f"{URL}{parent.id}/subtasks/", {"title": "S", "description": "d"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["parent"], parent.id)
        listed = self.client.get(f"{URL}{parent.id}/subtasks/").json()
        self.assertEqual(listed["count"], 1)
        self.assertEqual(self.client.get(f"{URL}{parent.id}/").json()["subtask_count"], 1)

    def test_subtask_of_subtask_is_400(self):
        parent = self.make()
        child = self.make(parent=parent)
        r = self.client.post(f"{URL}{child.id}/subtasks/", {"title": "S", "description": "d"}, format="json")
        self.assertErrorShape(r, 400, "INVALID_OPERATION")
        self.assertErrorShape(self.client.post(f"{URL}{child.id}/breakdown/"), 400, "INVALID_OPERATION")
        self.assertEqual(Task.objects.count(), 2)

    def test_subtask_validation_and_unknown_parent(self):
        parent = self.make()
        self.assertErrorShape(self.client.post(f"{URL}{parent.id}/subtasks/", {"title": ""}, format="json"),
                              400, "VALIDATION_ERROR")
        self.assertErrorShape(self.client.post(f"{URL}9999/subtasks/", {"title": "a", "description": "b"},
                                               format="json"), 404, "NOT_FOUND")
        self.assertErrorShape(self.client.get(f"{URL}9999/subtasks/"), 404, "NOT_FOUND")
        self.assertErrorShape(self.client.post(f"{URL}9999/breakdown/"), 404, "NOT_FOUND")

    def test_cascade_delete(self):
        parent = self.make()
        self.make(parent=parent)
        self.make(parent=parent)
        self.client.delete(f"{URL}{parent.id}/")
        self.assertFalse(Task.objects.exists())

    def test_breakdown_splits_on_and_commas(self):
        parent = self.make(title="Buy milk, eggs and bread", priority="high",
                           due_date=datetime.date(2026, 12, 1))
        r = self.client.post(f"{URL}{parent.id}/breakdown/")
        self.assertEqual(r.status_code, 201, r.content)
        titles = [s["title"] for s in r.json()["subtasks"]]
        self.assertEqual(titles, ["Buy milk", "Eggs", "Bread"])
        self.assertTrue(all(s["priority"] == "high" and s["due_date"] == "2026-12-01"
                            for s in r.json()["subtasks"]))
        self.assertEqual(parent.subtasks.count(), 3)

    def test_breakdown_template(self):
        parent = self.make(title="Pay rent")
        r = self.client.post(f"{URL}{parent.id}/breakdown/")
        self.assertEqual(len(r.json()["subtasks"]), 3)

    def test_breakdown_one_bad_item_saves_none(self):
        parent = self.make()
        items = [{"title": "ok", "description": "d"}, {"title": "", "description": "d"}]
        with mock.patch("tasks.ai.break_down_task", return_value=items):
            r = self.client.post(f"{URL}{parent.id}/breakdown/")
        err = self.assertErrorShape(r, 502, "AI_OUTPUT_INVALID")
        self.assertIn("subtasks[1].title", self.issues(err))
        self.assertEqual(parent.subtasks.count(), 0)

    def test_breakdown_empty_list_or_exception(self):
        parent = self.make()
        with mock.patch("tasks.ai.break_down_task", return_value=[]):
            self.assertErrorShape(self.client.post(f"{URL}{parent.id}/breakdown/"), 502, "AI_OUTPUT_INVALID")
        with mock.patch("tasks.ai.break_down_task", side_effect=ValueError), \
                self.assertLogs("tasks.views", "ERROR"):
            self.assertErrorShape(self.client.post(f"{URL}{parent.id}/breakdown/"), 502, "AI_PARSER_FAILED")
        self.assertEqual(parent.subtasks.count(), 0)


class IdempotencyTests(Base):
    def post(self, url, body, key):
        return self.client.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY=key)

    def test_same_key_same_body_creates_once(self):
        body = {"title": "Once", "description": "only"}
        first = self.post(URL, body, "k1")
        second = self.post(URL, body, "k1")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(second["Idempotent-Replayed"], "true")
        self.assertEqual(Task.objects.count(), 1)

    def test_same_key_different_body_is_422(self):
        self.post(URL, {"title": "A", "description": "x"}, "k2")
        r = self.post(URL, {"title": "B", "description": "x"}, "k2")
        self.assertErrorShape(r, 422, "IDEMPOTENCY_KEY_REUSED")
        self.assertEqual(Task.objects.count(), 1)

    def test_same_key_other_endpoint_is_422(self):
        self.assertEqual(self.post(URL, {"title": "A", "description": "x"}, "k3").status_code, 201)
        r = self.post(URL + "from-text/", {"text": "Call mom tomorrow"}, "k3")
        self.assertErrorShape(r, 422, "IDEMPOTENCY_KEY_REUSED")

    def test_failures_are_not_stored(self):
        bad = self.post(URL, {"title": "", "description": "x"}, "k4")
        self.assertEqual(bad.status_code, 400)
        good = self.post(URL, {"title": "Fixed", "description": "x"}, "k4")
        self.assertEqual(good.status_code, 201)

    def test_from_text_parser_not_called_on_replay(self):
        body = {"text": "Call mom tomorrow"}
        with mock.patch("tasks.ai.parse_task_text", wraps=__import__("tasks.ai").ai.parse_task_text) as spy:
            self.post(URL + "from-text/", body, "k5")
            self.post(URL + "from-text/", body, "k5")
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(Task.objects.count(), 1)

    def test_breakdown_replay(self):
        parent = self.make(title="Wash car and walk dog")
        self.post(f"{URL}{parent.id}/breakdown/", {}, "k6")
        self.post(f"{URL}{parent.id}/breakdown/", {}, "k6")
        self.assertEqual(parent.subtasks.count(), 2)

    def test_blank_key_rejected(self):
        r = self.post(URL, {"title": "A", "description": "x"}, "   ")
        self.assertErrorShape(r, 400, "VALIDATION_ERROR")


class ListTests(Base):
    def setUp(self):
        super().setUp()
        self.make(title="Pay rent", priority="high", due_date=datetime.date(2026, 12, 1))
        self.make(title="Pay phone bill", priority="low", due_date=datetime.date(2026, 12, 5))
        self.make(title="Pay tax", priority="medium", due_date=datetime.date(2026, 12, 3), completed=True)
        for i in range(12):
            self.make(title=f"Chore {i}", priority="low")

    def test_filter_search_order_paginate_together(self):
        r = self.client.get(URL, {"completed": "false", "search": "pay", "ordering": "-priority",
                                  "page_size": 1, "page": 2})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["count"], 2)
        self.assertEqual([t["title"] for t in body["results"]], ["Pay phone bill"])

    def test_priority_ordering_is_semantic(self):
        r = self.client.get(URL, {"search": "pay", "ordering": "priority"})
        self.assertEqual([t["priority"] for t in r.json()["results"]], ["low", "medium", "high"])

    def test_date_range(self):
        r = self.client.get(URL, {"due_after": "2026-12-02", "due_before": "2026-12-05"})
        self.assertEqual(r.json()["count"], 2)

    def test_default_page_size(self):
        r = self.client.get(URL).json()
        self.assertEqual((r["count"], len(r["results"])), (15, 10))

    def test_bad_query_params_use_error_shape(self):
        self.assertErrorShape(self.client.get(URL, {"priority": "urgent"}), 400, "VALIDATION_ERROR")
        self.assertErrorShape(self.client.get(URL, {"due_before": "2026-02-30"}), 400, "VALIDATION_ERROR")
        self.assertErrorShape(self.client.get(URL, {"ordering": "password"}), 400, "VALIDATION_ERROR")
        self.assertErrorShape(self.client.get(URL, {"page": 99}), 404, "NOT_FOUND")

    def test_method_not_allowed_shape(self):
        self.assertErrorShape(self.client.delete(URL), 405, "METHOD_NOT_ALLOWED")
