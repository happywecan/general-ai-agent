"""Logging, tracing and metrics.

Logs: one JSON object per line on stdout, always. Every line carries the trace id.
Traces, metrics and a copy of the logs go to any OpenTelemetry backend when
OTEL_EXPORTER_OTLP_ENDPOINT is set. Prompts, answers and tool data are NOT recorded unless
TRACE_CONTENT=true, because they contain users' private data.
"""
import json
import logging
import sys
import time
import traceback
from contextlib import contextmanager
from datetime import UTC, datetime

from opentelemetry import logs, metrics, trace

from . import config

STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName", "color_message"}
SKIP_PATHS = "health,/icons,/vendor,\\.css,\\.js,/callback"  # callback URLs carry login codes

tracer = trace.get_tracer("agent")
meter = metrics.get_meter("agent")
token_usage = meter.create_histogram("gen_ai.client.token.usage", "{token}", "Tokens per model call")
model_duration = meter.create_histogram("gen_ai.client.operation.duration", "s", "Model call duration")
tool_duration = meter.create_histogram("agent.tool.duration", "s", "Tool call duration")
cost_usd = meter.create_counter("agent.cost", "USD", "Estimated model cost")


def redact(text: str) -> str:
    for secret in config.SECRETS:
        text = text.replace(secret, "***")
    return text


def _clean(value):
    if isinstance(value, bool | int | float) or value is None:
        return value
    return redact(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))


def _fields(record) -> dict:
    out = {k: _clean(v) for k, v in vars(record).items() if k not in STANDARD and v is not None}
    if record.exc_info and record.exc_info[0]:
        out["exception.type"] = record.exc_info[0].__name__
        out["exception.stacktrace"] = redact("".join(traceback.format_exception(*record.exc_info)))[-8000:]
    return out


class JsonFormatter(logging.Formatter):
    def format(self, record):
        ctx = trace.get_current_span().get_span_context()
        return json.dumps({
            **_fields(record),  # first, so that extra data can never replace the standard fields
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname, "logger": record.name, "event": redact(record.getMessage()),
            **({"trace_id": f"{ctx.trace_id:032x}", "span_id": f"{ctx.span_id:016x}"} if ctx.is_valid else {})}, ensure_ascii=False)


class OtelHandler(logging.Handler):
    LEVELS = {"DEBUG": 5, "INFO": 9, "WARNING": 13, "ERROR": 17, "CRITICAL": 21}

    def emit(self, record):
        logs.get_logger(record.name).emit(logs.LogRecord(
            timestamp=int(record.created * 1e9), observed_timestamp=time.time_ns(),
            severity_text=record.levelname, severity_number=logs.SeverityNumber(self.LEVELS.get(record.levelname, 9)),
            body=redact(record.getMessage()), attributes={k: v for k, v in _fields(record).items() if v is not None}))


def setup(service: str, app=None):
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(config.LOG_LEVEL)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).handlers = []
        logging.getLogger(name).propagate = True
    for name in ("uvicorn.access", "httpx", "httpx2", "google_genai", "mcp", "opentelemetry"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if not config.OTEL_ENDPOINT:
        return

    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({"service.name": service, "service.version": config.VERSION})
    traces = TracerProvider(resource=resource)
    traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(traces)
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[
        PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=15_000)]))
    provider = LoggerProvider(resource=resource)
    provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    logs.set_logger_provider(provider)
    root.addHandler(OtelHandler())
    PsycopgInstrumentor().instrument()
    HTTPXClientInstrumentor().instrument()
    if app:
        FastAPIInstrumentor.instrument_app(app, excluded_urls=SKIP_PATHS, exclude_spans=["receive", "send"])


@contextmanager
def span(name, **attributes):
    """A span that records failures. Attribute names use '__' for '.'."""
    with tracer.start_as_current_span(name, attributes={
            k.replace("__", "."): v for k, v in attributes.items() if v is not None}) as s:
        yield s


def content(s, key, value):
    if config.TRACE_CONTENT:
        s.set_attribute(key, redact(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str))[:8000])


def trace_id() -> str:
    ctx = trace.get_current_span().get_span_context()
    return f"{ctx.trace_id:032x}" if ctx.is_valid else ""
