import json
import logging

from app.core.context import request_id_var, run_id_var
from app.core.logging import JsonFormatter


def make_record(**extra):
    record = logging.LogRecord("app.test", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_lines_carry_context_and_extra_fields():
    req_token = request_id_var.set("req-123")
    run_token = run_id_var.set("run-456")
    try:
        line = JsonFormatter().format(make_record(architecture="react"))
    finally:
        request_id_var.reset(req_token)
        run_id_var.reset(run_token)
    payload = json.loads(line)
    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["request_id"] == "req-123"
    assert payload["run_id"] == "run-456"
    assert payload["architecture"] == "react"


def test_no_trace_fields_without_an_active_span():
    payload = json.loads(JsonFormatter().format(make_record()))
    assert "trace_id" not in payload
    assert "request_id" not in payload
