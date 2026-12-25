"""structlog JSON logging with a redaction processor for secrets and email addresses."""

import logging
import re
import sys
from collections.abc import Mapping
from typing import Any, cast

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

SENSITIVE_KEY = re.compile(r"password|token|secret|authorization|refresh", re.IGNORECASE)
EMAIL = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)\.([A-Za-z]{2,})")
JWT = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _mask_email(match: re.Match[str]) -> str:
    local, domain, suffix = match.groups()
    return f"{local[0]}***@{domain[0]}***.{suffix}"


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return EMAIL.sub(_mask_email, JWT.sub("[redacted]", value))
    if isinstance(value, Mapping):
        return {
            key: _scrub(item) for key, item in value.items() if not SENSITIVE_KEY.search(str(key))
        }
    if isinstance(value, (list, tuple, set)):
        return [_scrub(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _scrub(str(value))


def redact(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """Drop sensitive keys and mask emails and JWTs, at any depth."""
    # ProcessorFormatter keeps its own bookkeeping under keys starting with "_".
    internal = {key: value for key, value in event_dict.items() if key.startswith("_")}
    public = {key: value for key, value in event_dict.items() if not key.startswith("_")}
    return {**cast(dict[str, Any], _scrub(public)), **internal}


def _shared_processors() -> list[Processor]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        # Format tracebacks before redacting, so their text is scrubbed too.
        structlog.processors.format_exc_info,
        redact,
    ]


def build_formatter(json_logs: bool = True) -> logging.Formatter:
    renderer: Processor = (
        structlog.processors.JSONRenderer() if json_logs else structlog.dev.ConsoleRenderer()
    )
    return structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=_shared_processors(),
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
    )


class _PayflowHandler(logging.StreamHandler):  # type: ignore[type-arg]
    def emit(self, record: logging.LogRecord) -> None:
        # Follow sys.stdout if it is swapped after configuration, as test capture does.
        self.stream = sys.stdout
        super().emit(record)


def configure_logging(level: str = "INFO", json_logs: bool = True) -> None:
    structlog.configure(
        processors=[
            *_shared_processors(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    handler = _PayflowHandler(sys.stdout)
    handler.setFormatter(build_formatter(json_logs))
    root = logging.getLogger()
    root.handlers = [h for h in root.handlers if not isinstance(h, _PayflowHandler)]
    root.addHandler(handler)
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True
    # The request logging middleware writes the access line; uvicorn's would repeat it.
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return cast(structlog.stdlib.BoundLogger, structlog.get_logger(name))
