"""In-memory idempotency for POST endpoints.

Store shape: {key: {"body": <fingerprint>, "response": <data>, "status": <int>}}

- No Idempotency-Key header -> the request runs normally.
- Same key + same body      -> the stored response is returned; nothing runs.
- Same key + different body -> 422 IDEMPOTENCY_KEY_REUSED.
- Only 2xx responses are stored, so a client can fix bad input and retry
  with the same key.

The store lives in process memory: it is lost on restart and not shared
between worker processes. Good enough for this project; production would use
Redis or a DB table with an expiry.
"""
import json
import threading
from collections import defaultdict
from functools import wraps

from django.core.serializers.json import DjangoJSONEncoder
from rest_framework import status
from rest_framework.response import Response

from .errors import error_response

IDEMPOTENCY_STORE = {}
_key_locks = defaultdict(threading.Lock)
_guard = threading.Lock()
MAX_KEY_LENGTH = 255


def clear_store():
    with _guard:
        IDEMPOTENCY_STORE.clear()
        _key_locks.clear()


def _fingerprint(request):
    # The same key used on a different endpoint counts as a different body.
    return json.dumps(
        {"method": request.method, "path": request.path, "body": request.data},
        sort_keys=True,
        cls=DjangoJSONEncoder,
    )


def idempotent(view_method):
    @wraps(view_method)
    def wrapper(self, request, *args, **kwargs):
        key = request.headers.get("Idempotency-Key")
        if request.method != "POST" or key is None:
            return view_method(self, request, *args, **kwargs)

        key = key.strip()
        if not key or len(key) > MAX_KEY_LENGTH:
            return error_response(
                "VALIDATION_ERROR",
                "Validation failed",
                [{"field": "Idempotency-Key",
                  "issue": f"must be 1-{MAX_KEY_LENGTH} non-blank characters"}],
                status.HTTP_400_BAD_REQUEST,
            )

        fingerprint = _fingerprint(request)
        with _guard:
            lock = _key_locks[key]

        # Per-key lock: two concurrent retries with the same key cannot both
        # run the handler and create two rows.
        with lock:
            entry = IDEMPOTENCY_STORE.get(key)
            if entry is not None:
                if entry["body"] != fingerprint:
                    return error_response(
                        "IDEMPOTENCY_KEY_REUSED",
                        "Idempotency-Key was already used with a different request body",
                        [{"field": "Idempotency-Key",
                          "issue": "reuse the key only to retry the exact same request"}],
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                    )
                return Response(
                    entry["response"],
                    status=entry["status"],
                    headers={"Idempotent-Replayed": "true"},
                )

            response = view_method(self, request, *args, **kwargs)
            if 200 <= response.status_code < 300:
                IDEMPOTENCY_STORE[key] = {
                    "body": fingerprint,
                    # Plain JSON copy, so later changes to the task don't leak in.
                    "response": json.loads(json.dumps(response.data, cls=DjangoJSONEncoder)),
                    "status": response.status_code,
                }
            return response

    return wrapper
