"""
Central logging configuration: stderr always, optional rotating file
handler (settings.log_file), optional JSON lines (settings.log_json),
and a request_id on every record (via app.core.middleware's filter).
Covers the root logger plus uvicorn's loggers so the whole process logs
through one pipeline.
"""

import json
import logging
import logging.config
from datetime import datetime, timezone

from app.core.config import settings
from app.core.middleware import RequestIDLogFilter

TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(request_id)s]: %(message)s"


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts/level/logger/message/request_id."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        return json.dumps({
            "ts": datetime.fromtimestamp(
                record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "request_id": getattr(record, "request_id", "-"),
        })


def configure_logging() -> None:
    """Configure process-wide logging. Safe to call more than once."""
    if settings.log_json:
        formatter = {"()": JsonFormatter}
    else:
        formatter = {"format": TEXT_FORMAT}

    handlers = {
        "stderr": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
            "formatter": "default",
            "filters": ["request_id"],
        },
    }
    handler_names = ["stderr"]

    if settings.log_file:
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": settings.log_file,
            "maxBytes": 10 * 1024 * 1024,
            "backupCount": 5,
            "formatter": "default",
            "filters": ["request_id"],
        }
        handler_names.append("file")

    logging.config.dictConfig({
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "request_id": {"()": RequestIDLogFilter},
        },
        "formatters": {
            "default": formatter,
        },
        "handlers": handlers,
        "root": {
            "level": "INFO",
            "handlers": handler_names,
        },
        "loggers": {
            "uvicorn": {
                "level": "INFO", "handlers": handler_names, "propagate": False,
            },
            "uvicorn.error": {
                "level": "INFO", "handlers": handler_names, "propagate": False,
            },
            "uvicorn.access": {
                "level": "INFO", "handlers": handler_names, "propagate": False,
            },
        },
    })
