import datetime

from rest_framework import serializers

from .models import Task

PRIORITIES = [c[0] for c in Task.Priority.choices]
RECURRENCES = [c[0] for c in Task.Recurrence.choices]


class StrictBooleanField(serializers.BooleanField):
    """DRF's BooleanField accepts "yes", "1", "on"... We only accept real JSON booleans."""

    def to_internal_value(self, data):
        if isinstance(data, bool):
            return data
        raise serializers.ValidationError("must be a boolean (true or false)")


class StrictDateField(serializers.Field):
    """Only a real calendar date in YYYY-MM-DD form. 2026-02-30 is rejected."""

    def to_internal_value(self, data):
        if not isinstance(data, str):
            raise serializers.ValidationError("must be a date string in YYYY-MM-DD format")
        try:
            # strptime rejects impossible dates such as 2026-02-30.
            parsed = datetime.datetime.strptime(data, "%Y-%m-%d").date()
        except ValueError:
            raise serializers.ValidationError("must be a real date in YYYY-MM-DD format")
        if data != parsed.isoformat():  # strptime accepts "2026-1-5"; we don't
            raise serializers.ValidationError("must be a real date in YYYY-MM-DD format")
        return parsed

    def to_representation(self, value):
        return value.isoformat() if value else None


class NonEmptyCharField(serializers.CharField):
    default_error_messages = {
        "blank": "must not be empty",
        "required": "is required",
        "null": "must not be null",
        "invalid": "must be a string",
    }

    def __init__(self, **kwargs):
        kwargs.setdefault("allow_blank", False)
        kwargs.setdefault("trim_whitespace", True)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        # CharField would happily turn 123 or True into "123"/"True".
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class TaskSerializer(serializers.ModelSerializer):
    title = NonEmptyCharField(max_length=200)
    description = NonEmptyCharField()
    completed = StrictBooleanField(required=False, default=False)
    due_date = StrictDateField(required=False, allow_null=True)
    priority = serializers.ChoiceField(
        choices=PRIORITIES,
        required=False,
        default=Task.Priority.MEDIUM,
        error_messages={"invalid_choice": f"must be one of: {', '.join(PRIORITIES)}"},
    )
    recurrence = serializers.ChoiceField(
        choices=RECURRENCES,
        required=False,
        allow_null=True,
        error_messages={"invalid_choice": f"must be one of: {', '.join(RECURRENCES)} (or null)"},
    )
    subtask_count = serializers.SerializerMethodField()

    class Meta:
        model = Task
        fields = [
            "id",
            "title",
            "description",
            "completed",
            "due_date",
            "priority",
            "recurrence",
            "parent",
            "subtask_count",
            "created_at",
            "updated_at",
        ]
        # parent is set only through /tasks/{id}/subtasks/ and /breakdown/.
        read_only_fields = ["id", "parent", "subtask_count", "created_at", "updated_at"]

    def get_subtask_count(self, obj):
        return obj.subtasks.count()

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError(
                {"non_field_errors": ["request body must be a JSON object"]}
            )
        # Reject unknown fields instead of silently ignoring typos like "titel".
        # Other read-only fields (id, created_at...) are ignored so a client can
        # GET a task and PUT it back; parent is rejected so nobody thinks it worked.
        unknown = set(data) - set(self.fields)
        errors = {name: ["unknown field"] for name in sorted(unknown)}
        if "parent" in data:
            errors["parent"] = ["is read-only; use POST /api/tasks/{id}/subtasks/"]
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class FromTextSerializer(serializers.Serializer):
    text = NonEmptyCharField(max_length=1000)

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError(
                {"non_field_errors": ["request body must be a JSON object"]}
            )
        return super().to_internal_value(data)
