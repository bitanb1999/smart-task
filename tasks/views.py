import logging

from django.db import transaction
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import SearchFilter
from rest_framework.response import Response

from . import ai
from .errors import error_response, not_found, serializer_errors_to_details, validation_error
from .filters import TaskFilter, TaskOrderingFilter, TaskPagination
from .idempotency import idempotent
from .models import Task
from .serializers import FromTextSerializer, TaskSerializer

logger = logging.getLogger(__name__)


def ai_output_invalid(details):
    return error_response(
        "AI_OUTPUT_INVALID",
        "The task parser returned data that failed validation; nothing was saved",
        details,
        status.HTTP_502_BAD_GATEWAY,
    )


def ai_failed(what):
    return error_response(
        "AI_PARSER_FAILED",
        f"The {what} failed; nothing was saved",
        [],
        status.HTTP_502_BAD_GATEWAY,
    )


def nesting_not_allowed(task):
    return error_response(
        "INVALID_OPERATION",
        "A subtask cannot have subtasks of its own",
        [{"field": "id", "issue": f"task {task.id} is a subtask of task {task.parent_id}"}],
        status.HTTP_400_BAD_REQUEST,
    )


class TaskViewSet(viewsets.ModelViewSet):
    serializer_class = TaskSerializer
    pagination_class = TaskPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, TaskOrderingFilter]
    filterset_class = TaskFilter
    search_fields = ["title", "description"]
    ordering_fields = ["due_date", "priority", "created_at", "updated_at", "title", "id"]
    ordering = ["-created_at"]

    def get_queryset(self):
        return Task.objects.annotate(
            priority_rank=Case(
                When(priority="low", then=Value(0)),
                When(priority="medium", then=Value(1)),
                When(priority="high", then=Value(2)),
                output_field=IntegerField(),
            )
        )

    def _get_task(self, pk):
        """Return (task, None) or (None, 404 response). Query-string filters
        are deliberately not applied to detail lookups."""
        try:
            return Task.objects.get(pk=int(pk)), None
        except (ValueError, TypeError, Task.DoesNotExist):
            return None, not_found("Task", pk)

    # ---------------------------------------------------------------- CRUD

    @idempotent
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return validation_error(serializer.errors)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def retrieve(self, request, pk=None, *args, **kwargs):
        task, error = self._get_task(pk)
        if error:
            return error
        return Response(self.get_serializer(task).data)

    def update(self, request, pk=None, *args, **kwargs):
        task, error = self._get_task(pk)
        if error:
            return error
        partial = kwargs.pop("partial", False)
        serializer = self.get_serializer(task, data=request.data, partial=partial)
        if not serializer.is_valid():
            return validation_error(serializer.errors)
        serializer.save()
        return Response(serializer.data)

    def destroy(self, request, pk=None, *args, **kwargs):
        task, error = self._get_task(pk)
        if error:
            return error
        task.delete()  # on_delete=CASCADE removes its subtasks too
        return Response(status=status.HTTP_204_NO_CONTENT)

    # ------------------------------------------------- natural-language create

    @action(detail=False, methods=["post"], url_path="from-text")
    @idempotent
    def from_text(self, request):
        incoming = FromTextSerializer(data=request.data)
        if not incoming.is_valid():
            return validation_error(incoming.errors)

        try:
            parser = ai.get_task_parser()
        except ai.LLMUnavailable:
            return error_response(
                "AI_UNAVAILABLE",
                "The AI parser is not configured (LLM_API_KEY is missing)",
                [],
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            parsed = parser(incoming.validated_data["text"], timezone.localdate())
        except Exception:
            logger.exception("parse_task_text raised")
            return ai_failed("task parser")

        # Never trust the output: it goes through the same serializer as user input.
        if not isinstance(parsed, dict):
            return ai_output_invalid(
                [{"field": "non_field_errors", "issue": "parser must return an object"}]
            )
        serializer = TaskSerializer(data=parsed)
        if not serializer.is_valid():
            return ai_output_invalid(serializer_errors_to_details(serializer.errors))
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    # ------------------------------------------------------------ subtasks

    @action(detail=True, methods=["get", "post"])
    @idempotent
    def subtasks(self, request, pk=None):
        parent, error = self._get_task(pk)
        if error:
            return error

        if request.method == "GET":
            queryset = self.filter_queryset(self.get_queryset().filter(parent=parent))
            page = self.paginate_queryset(queryset)
            return self.get_paginated_response(self.get_serializer(page, many=True).data)

        if parent.is_subtask:
            return nesting_not_allowed(parent)
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return validation_error(serializer.errors)
        serializer.save(parent=parent)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    @idempotent
    def breakdown(self, request, pk=None):
        task, error = self._get_task(pk)
        if error:
            return error
        if task.is_subtask:
            return nesting_not_allowed(task)

        try:
            items = ai.break_down_task(task)
        except Exception:
            logger.exception("break_down_task raised")
            return ai_failed("task breakdown")

        if not isinstance(items, list) or not items:
            return ai_output_invalid(
                [{"field": "subtasks", "issue": "breakdown must return a non-empty list"}]
            )

        # Validate every item first; if any is bad, save none.
        serializers, details = [], []
        for index, item in enumerate(items):
            serializer = TaskSerializer(data=item)
            if not serializer.is_valid():
                details += serializer_errors_to_details(serializer.errors, f"subtasks[{index}]")
            serializers.append(serializer)
        if details:
            return ai_output_invalid(details)

        with transaction.atomic():
            for serializer in serializers:
                serializer.save(parent=task)

        return Response(
            {"parent": task.id, "subtasks": [s.data for s in serializers]},
            status=status.HTTP_201_CREATED,
        )
