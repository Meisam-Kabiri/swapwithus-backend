import json
import logging
import sys
from unittest.mock import patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.logging_config import CloudLoggingFormatter, setup_logging
from app.main import app

PROJECT = "test-project"
TRACE_HEADER = "105445aa7843bc8bf206b12000100000/1;o=1"


class JsonCapture(logging.Handler):
    """Collects every line exactly as it would reach Cloud Logging."""

    def __init__(self):
        super().__init__()
        self.setFormatter(CloudLoggingFormatter(PROJECT))
        self.lines = []

    def emit(self, record):
        self.lines.append(json.loads(self.format(record)))


@pytest.fixture
def captured():
    app.state.limiter.enabled = False
    handler = JsonCapture()
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    yield handler.lines
    root.removeHandler(handler)
    root.setLevel(old_level)


async def get(path, headers=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path, headers=headers or {})


def app_lines(lines, logger_prefix="app."):
    return [line for line in lines if line["logger"].startswith(logger_prefix)]


async def test_log_lines_carry_the_cloud_run_trace(captured):
    response = await get("/api/health", {"X-Cloud-Trace-Context": TRACE_HEADER})

    assert response.status_code == 200
    [line] = [l for l in app_lines(captured) if "Health check" in l["message"]]
    assert line["severity"] == "INFO"
    assert line["logging.googleapis.com/trace"] == (
        f"projects/{PROJECT}/traces/105445aa7843bc8bf206b12000100000"
    )
    assert line["logging.googleapis.com/spanId"] == "1"
    assert line["logging.googleapis.com/trace_sampled"] is True


async def test_middleware_writes_no_request_line_of_its_own(captured):
    await get("/api/health")

    assert [l["message"] for l in app_lines(captured)] == ["Health check endpoint accessed"]


async def test_verified_user_is_attached_and_does_not_leak_into_the_next_request(
    create_db_pool, captured
):
    uid = f"user_{uuid4()}"
    # Removing a favorite writes a log line, so it shows whether the user was attached
    with patch("app.middleware.auth.firebase_auth.verify_id_token", return_value={"uid": uid}):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.delete(
                f"/api/favorites/{uuid4()}", headers={"Authorization": "Bearer fake"}
            )
    assert response.status_code == 200, response.text

    await get("/api/health")

    logged_in = [l for l in app_lines(captured) if l.get("user_id") == uid]
    anonymous = [l for l in app_lines(captured) if "Health check" in l["message"]]
    assert logged_in, "the favorites request should log at least one line with the user"
    assert "user_id" not in anonymous[0]
    assert logged_in[0]["request_id"] != anonymous[0]["request_id"]


def test_errors_are_marked_as_errors_with_their_stack_trace():
    formatter = CloudLoggingFormatter(PROJECT)
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.getLogger("app.test").makeRecord(
            "app.test", logging.ERROR, __file__, 1, "Upload failed", None, sys.exc_info()
        )

    line = json.loads(formatter.format(record))

    assert line["severity"] == "ERROR"
    assert line["message"].startswith("Upload failed\nTraceback")
    assert "ValueError: boom" in line["message"]


def test_lines_outside_a_request_have_no_request_fields():
    record = logging.getLogger("app.test").makeRecord(
        "app.test", logging.WARNING, __file__, 1, "Startup warning", None, None
    )

    line = json.loads(CloudLoggingFormatter(PROJECT).format(record))

    assert line["severity"] == "WARNING"
    assert not {"request_id", "user_id", "logging.googleapis.com/trace"} & line.keys()


def test_cloud_run_gets_json_and_uvicorn_errors_go_through_it(monkeypatch):
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    saved_uvicorn = {n: logging.getLogger(n).handlers[:] for n in ("uvicorn", "uvicorn.error")}
    monkeypatch.setenv("K_SERVICE", "swapwithus-backend")
    try:
        setup_logging()
        [handler] = root.handlers
        assert isinstance(handler.formatter, CloudLoggingFormatter)
        assert logging.getLogger("uvicorn.error").handlers == [handler]
    finally:
        root.handlers, _ = saved
        root.setLevel(saved[1])
        for name, handlers in saved_uvicorn.items():
            logging.getLogger(name).handlers = handlers
