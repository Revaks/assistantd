"""Structured logging (plan Task 13): the plan's test verbatim, then the failure modes of the format."""

import json
import logging
import re
import sys
from contextlib import contextmanager

import pytest

from assistantd.logging_setup import JsonFormatter, configure_logging


# --- tests from the plan ---------------------------------------------------


def test_json_formatter_fields():
    fmt = JsonFormatter()
    rec = logging.LogRecord("assistantd.scheduler", logging.INFO, __file__, 1, "tick", (), None)
    rec.event = "scheduler.tick"; rec.run_id = "r1"
    out = json.loads(fmt.format(rec))
    assert out["level"] == "INFO" and out["component"] == "scheduler"
    assert out["event"] == "scheduler.tick" and out["msg"] == "tick" and out["run_id"] == "r1"
    assert out["ts"].endswith("Z")


# --- own tests -------------------------------------------------------------


def record(name="assistantd.test", level=logging.INFO, msg="hello", args=(), exc_info=None):
    return logging.LogRecord(name, level, __file__, 1, msg, args, exc_info)


def parsed(text):
    return json.loads(JsonFormatter().format(text))


def test_a_record_becomes_one_line_of_json_with_the_required_fields():
    out = JsonFormatter().format(record())
    assert "\n" not in out
    got = json.loads(out)
    assert got == {"ts": got["ts"], "level": "INFO", "component": "test", "event": "", "msg": "hello"}
    assert list(got) == ["ts", "level", "component", "event", "msg"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", got["ts"])


def test_optional_fields_are_there_only_when_the_record_has_them():
    rec = record()
    rec.def_id = "backup"
    rec.monitor_id = "disk"
    out = parsed(rec)
    assert out["def_id"] == "backup" and out["monitor_id"] == "disk" and "run_id" not in out
    empty = record()
    empty.run_id = None
    assert "run_id" not in parsed(empty)                  # none is no value
    full = record()
    full.run_id = "r1"; full.def_id = "d"; full.monitor_id = "m"
    assert list(parsed(full))[-3:] == ["run_id", "def_id", "monitor_id"]


def test_message_arguments_are_interpolated():
    assert parsed(record(msg="tick %s", args=("x",)))["msg"] == "tick x"


def test_a_level_and_a_name_outside_the_package_are_kept_as_they_are():
    out = parsed(record(name="other.lib", level=logging.WARNING))
    assert out["level"] == "WARNING" and out["component"] == "other.lib"


def test_the_component_drops_only_the_package_prefix():
    assert parsed(record(name="assistantd.channels.telegram"))["component"] == "channels.telegram"
    assert parsed(record(name="assistantd"))["component"] == "assistantd"


def test_an_exception_comes_as_text_in_error_and_nothing_without_one():
    try:
        raise ValueError("boom")
    except ValueError:
        rec = record(msg="failed", exc_info=sys.exc_info())
    out = parsed(rec)
    assert "Traceback" in out["error"] and "ValueError: boom" in out["error"]
    assert out["msg"] == "failed"
    assert "error" not in parsed(record())


def test_the_text_stays_readable_utf8():
    out = JsonFormatter().format(record(msg="привет, чай ☕"))
    assert "привет" in out and "☕" in out
    assert json.loads(out)["msg"] == "привет, чай ☕"


def test_a_value_that_json_cannot_take_is_told_as_text():
    rec = record()
    rec.run_id = object()
    assert isinstance(parsed(rec)["run_id"], str)


@contextmanager
def root_logging():
    """Give the root logger back as it was: the configuration is process-wide."""
    root = logging.getLogger()
    names = ("aiogram", "aiohttp", "aiogram.event", "aiohttp.access", "assistantd.scheduler")
    saved = (list(root.handlers), root.level, {name: logging.getLogger(name).level for name in names})
    try:
        yield root
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        for name, level in saved[2].items():
            logging.getLogger(name).setLevel(level)


def test_configure_logging_puts_json_lines_on_stdout(capsys):
    with root_logging() as root:
        configure_logging()
        assert root.level == logging.INFO
        assert len(root.handlers) == 1
        handler = root.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        assert isinstance(handler.formatter, JsonFormatter)
        assert handler.stream is sys.stdout
        logging.getLogger("assistantd.scheduler").info("tick")
        line = capsys.readouterr().out.strip()
        assert json.loads(line)["component"] == "scheduler" and json.loads(line)["msg"] == "tick"
        assert logging.getLogger("aiogram").level == logging.WARNING
        assert logging.getLogger("aiohttp").level == logging.WARNING


def test_configure_logging_takes_the_level_and_replaces_what_was_there(capsys):
    with root_logging() as root:
        configure_logging("DEBUG")
        assert root.level == logging.DEBUG
        configure_logging()
        assert len(root.handlers) == 1 and root.level == logging.INFO      # not two handlers, not two lines
        logging.getLogger("assistantd.scheduler").debug("hidden")
        logging.getLogger("assistantd.scheduler").info("shown")
        assert capsys.readouterr().out.count("\n") == 1


def test_configure_logging_refuses_a_level_it_does_not_know():
    with root_logging():
        with pytest.raises(ValueError):
            configure_logging("LOUD")
