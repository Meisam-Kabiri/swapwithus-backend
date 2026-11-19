"""
Logging for the whole app, configured once at startup.

Cloud Run already logs every request (method, URL, status, latency), so this
does NOT write a line per request. It adds what Cloud Run can't know to the
app's own log lines:
  - the request's trace ID, so Logs Explorer groups a request's lines together
  - the logged-in user's UID, so you can filter by user
  - a proper severity, so errors are marked as errors

On Cloud Run each line is JSON. Locally it stays readable plain text.
"""

import json
import logging
import os
import sys
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

# A mutable dict per request. Sync dependencies run in a worker thread with a copy
# of the context, so they can't replace the value, but they can update this dict.
_request_context: ContextVar[dict | None] = ContextVar("request_log_context", default=None)


def set_log_user(uid: str) -> None:
    """Attach the verified user to the current request's log lines."""
    context = _request_context.get()
    if context is not None:
        context["user_id"] = uid


def _parse_cloud_trace(header: str) -> dict:
    """X-Cloud-Trace-Context looks like 'TRACE_ID/SPAN_ID;o=1'."""
    trace_id, _, rest = header.partition("/")
    span_id, _, options = rest.partition(";")
    return {"trace_id": trace_id or None, "span_id": span_id or None, "sampled": options == "o=1"}


class RequestContextMiddleware:
    """Sets up the per-request log context. Plain ASGI, so it doesn't buffer responses."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        trace_header = headers.get(b"x-cloud-trace-context", b"").decode("latin-1")
        context = _parse_cloud_trace(trace_header) if trace_header else {}
        context["request_id"] = uuid.uuid4().hex[:16]

        token = _request_context.set(context)
        try:
            await self.app(scope, receive, send)
        finally:
            _request_context.reset(token)


class CloudLoggingFormatter(logging.Formatter):
    """One JSON object per line, in the shape Google Cloud Logging understands."""

    def __init__(self, project_id: str | None = None):
        super().__init__()
        self.project_id = project_id

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            # Keeping the stack trace inside the message lets Error Reporting pick it up
            message = f"{message}\n{self.formatException(record.exc_info)}"

        entry = {
            "severity": record.levelname,
            "message": message,
            "logger": record.name,
            "time": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
        }

        context = _request_context.get()
        if context:
            entry["request_id"] = context.get("request_id")
            if context.get("user_id"):
                entry["user_id"] = context["user_id"]
            trace_id = context.get("trace_id")
            if trace_id and self.project_id:
                entry["logging.googleapis.com/trace"] = f"projects/{self.project_id}/traces/{trace_id}"
                entry["logging.googleapis.com/spanId"] = context.get("span_id")
                entry["logging.googleapis.com/trace_sampled"] = context.get("sampled", False)
            elif trace_id:
                entry["trace_id"] = trace_id

        return json.dumps(entry, default=str)


class _ContextTextFormatter(logging.Formatter):
    """Readable local format, with the user and request ID when there is one."""

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        context = _request_context.get()
        if context:
            user = f" user={context['user_id']}" if context.get("user_id") else ""
            line = f"{line} [request={context.get('request_id')}{user}]"
        return line


def setup_logging() -> None:
    """Configure logging once. JSON on Cloud Run (or with LOG_FORMAT=json), plain text locally."""
    use_json = bool(os.getenv("K_SERVICE")) or os.getenv("LOG_FORMAT") == "json"
    project_id = os.getenv("SWAPWITHUS_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT")

    handler = logging.StreamHandler(sys.stdout)
    if use_json:
        handler.setFormatter(CloudLoggingFormatter(project_id))
    else:
        handler.setFormatter(_ContextTextFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), handlers=[handler], force=True)

    # Uvicorn sets up its own plain-text handlers before importing the app. Send its
    # error log (including unhandled exceptions) through ours, so it gets a severity.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = [handler]
        uvicorn_logger.propagate = False
