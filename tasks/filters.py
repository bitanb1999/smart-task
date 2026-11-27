import django_filters
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.pagination import PageNumberPagination

from .models import Task


class TaskFilter(django_filters.FilterSet):
    completed = django_filters.BooleanFilter()
    priority = django_filters.ChoiceFilter(choices=Task.Priority.choices)
    recurrence = django_filters.ChoiceFilter(choices=Task.Recurrence.choices)
    due_date = django_filters.DateFilter()
    due_before = django_filters.DateFilter(field_name="due_date", lookup_expr="lte")
    due_after = django_filters.DateFilter(field_name="due_date", lookup_expr="gte")
    parent = django_filters.NumberFilter(field_name="parent_id")
    is_subtask = django_filters.BooleanFilter(method="filter_is_subtask")

    class Meta:
        model = Task
        fields = ["completed", "priority", "recurrence", "due_date", "parent"]

    def filter_is_subtask(self, queryset, name, value):
        return queryset.filter(parent__isnull=not value)


class TaskOrderingFilter(OrderingFilter):
    """- ?ordering=priority sorts low < medium < high (not alphabetically).
    - Unknown ordering fields are a 400, not silently ignored.
    - id is always the final tie-breaker so pages never overlap."""

    def get_ordering(self, request, queryset, view):
        params = request.query_params.get(self.ordering_param)
        if params:
            requested = [p.strip() for p in params.split(",") if p.strip()]
            allowed = set(getattr(view, "ordering_fields", []))
            bad = [p for p in requested if p.lstrip("-") not in allowed]
            if bad:
                raise ValidationError(
                    {"ordering": [f"unknown field(s): {', '.join(bad)}; "
                                  f"allowed: {', '.join(sorted(allowed))}"]}
                )
        ordering = list(super().get_ordering(request, queryset, view) or [])
        ordering = [
            ("-" if o.startswith("-") else "") + "priority_rank" if o.lstrip("-") == "priority" else o
            for o in ordering
        ]
        if not any(o.lstrip("-") == "id" for o in ordering):
            ordering.append("-id")
        return ordering


class TaskPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"
    max_page_size = 100
