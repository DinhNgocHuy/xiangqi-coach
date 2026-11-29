import json
import logging
from logging.handlers import RotatingFileHandler

from app.core.logging import JsonFormatter, configure_logging


def test_json_formatter_includes_extra_fields() -> None:
    record = logging.makeLogRecord(
        {"name": "x", "levelname": "INFO", "msg": "hello %s", "args": ("bạn",), "version": 1, "color_message": "c"}
    )
    out = json.loads(JsonFormatter().format(record))
    assert out["msg"] == "hello bạn" and out["level"] == "INFO" and out["version"] == 1
    assert "color_message" not in out and "args" not in out


def test_configure_logging_writes_json_lines_to_a_file(tmp_path) -> None:
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        path = configure_logging("INFO", tmp_path / "logs")
        assert path == tmp_path / "logs" / "backend.log"
        handler = next(h for h in root.handlers if isinstance(h, RotatingFileHandler))
        assert handler.maxBytes == 2 * 1024 * 1024 and handler.backupCount == 3
        logging.getLogger("x").info("xin chào", extra={"n": 1})
        handler.flush()
        line = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
        assert line["msg"] == "xin chào" and line["n"] == 1
    finally:
        for h in root.handlers:
            if isinstance(h, RotatingFileHandler):
                h.close()
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])


def test_configure_logging_falls_back_to_stderr(tmp_path) -> None:
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    (tmp_path / "logs").write_text("a file, not a directory")
    try:
        assert configure_logging("INFO", tmp_path / "logs") is None
        assert [type(h) for h in root.handlers] == [logging.StreamHandler]
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
