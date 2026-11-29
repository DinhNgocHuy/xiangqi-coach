"""Structured JSON logging (stdlib only). One JSON object per line, on stderr and in <data dir>/logs/backend.log."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOG_FILE = "backend.log"
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 3

# Attributes every LogRecord has; anything else came from `extra=` and is emitted as a field.
_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName", "color_message"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO", log_dir: Path | None = None) -> Path | None:
    """JSON lines on stderr and, when log_dir is given, also in a rotating log_dir/backend.log (~2 MB x 3 backups).

    Returns the log file path, or None when there is no file log (log_dir missing or not writable: stderr only).
    """
    formatter = JsonFormatter()
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    handlers: list[logging.Handler] = [stream]
    log_file: Path | None = None
    file_error: str | None = None
    if log_dir is not None:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                log_dir / LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8"
            )
        except OSError as e:
            file_error = str(e)
        else:
            file_handler.setFormatter(formatter)
            handlers.append(file_handler)
            log_file = log_dir / LOG_FILE
    root = logging.getLogger()
    for old in root.handlers:
        if isinstance(old, RotatingFileHandler) and old not in handlers:
            old.close()  # a previous configure_logging call: release its file
    root.handlers[:] = handlers
    root.setLevel(level)
    # uvicorn installs its own handlers; route its records through ours instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    if file_error is not None:
        logging.getLogger(__name__).warning(
            "file logging disabled, logging to stderr only", extra={"log_dir": str(log_dir), "error": file_error}
        )
    return log_file
