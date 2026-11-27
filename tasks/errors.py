"""One consistent error shape for every error response.

{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Validation failed",
    "details": [{"field": "title", "issue": "must not be empty"}]
  }
}
"""
import logging

from django.http import Http404
from rest_framework import exceptions, status
from rest_framework.response import Response
from rest_framework.views import exception_handler

logger = logging.getLogger(__name__)


def error_response(code, message, details=None, status_code=status.HTTP_400_BAD_REQUEST):
    return Response(
        {
            "error": {
                "code": str(code),
                "message": str(message),
                "details": details or [],
            }
        },
        status=status_code,
    )


def serializer_errors_to_details(errors, prefix=""):
    """Flatten serializer.errors (nested dicts/lists) into [{field, issue}]."""
    details = []

    def walk(value, field):
        if isinstance(value, dict):
            for key, sub in value.items():
                walk(sub, f"{field}.{key}" if field else str(key))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, (dict, list)):
                    walk(item, f"{field}[{index}]")
                else:
                    details.append({"field": field or "non_field_errors", "issue": str(item)})
        else:
            details.append({"field": field or "non_field_errors", "issue": str(value)})

    walk(errors, prefix)
    return details


def validation_error(errors, prefix=""):
    return error_response(
        "VALIDATION_ERROR",
        "Validation failed",
        serializer_errors_to_details(errors, prefix),
        status.HTTP_400_BAD_REQUEST,
    )


def not_found(resource="Task", pk=None):
    detail = [{"field": "id", "issue": f"no {resource.lower()} with id {pk}"}] if pk is not None else []
    return error_response("NOT_FOUND", f"{resource} not found", detail, status.HTTP_404_NOT_FOUND)


_CODES = {
    exceptions.ParseError: ("INVALID_JSON", "Request body is not valid JSON"),
    exceptions.NotFound: ("NOT_FOUND", "Resource not found"),
    exceptions.MethodNotAllowed: ("METHOD_NOT_ALLOWED", "Method not allowed"),
    exceptions.UnsupportedMediaType: ("UNSUPPORTED_MEDIA_TYPE", "Unsupported media type"),
    exceptions.NotAcceptable: ("NOT_ACCEPTABLE", "Not acceptable"),
    exceptions.Throttled: ("THROTTLED", "Too many requests"),
}


def custom_exception_handler(exc, context):
    """Safety net: anything DRF raises (bad JSON, router 404s, bad filter
    values, 405s) still comes back in the same error shape."""
    if isinstance(exc, Http404):
        exc = exceptions.NotFound()

    response = exception_handler(exc, context)
    if response is None:
        logger.exception("Unhandled error", exc_info=exc)
        return error_response(
            "INTERNAL_ERROR", "Something went wrong", [], status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    if isinstance(exc, exceptions.ValidationError):
        body = validation_error(exc.detail).data
    else:
        code, message = next(
            (v for cls, v in _CODES.items() if isinstance(exc, cls)),
            (getattr(exc, "default_code", "error").upper(), "Request failed"),
        )
        detail = getattr(exc, "detail", "")
        body = error_response(
            code, message, [{"field": "non_field_errors", "issue": str(detail)}] if detail else []
        ).data
    response.data = body
    return response
