import io
import logging

import pytest

from telegram_acp_bot.logging_context import configure_logging
from telegram_acp_bot.redaction import REDACTED, RedactingFilter, redact_argv, redact_text, register_secret

TOKEN = "123456:SECRET-token_value"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--telegram-token", TOKEN, "--x"], ["--telegram-token", REDACTED, "--x"]),
        (["--telegram-token=" + TOKEN], ["--telegram-token=" + REDACTED]),
        (["--telegram-t", TOKEN], ["--telegram-t", REDACTED]),
        (["--telegram-t=" + TOKEN], ["--telegram-t=" + REDACTED]),
        (["--telegram-token"], ["--telegram-token"]),
        (["--agent-command", "agent"], ["--agent-command", "agent"]),
        (["--"], ["--"]),
    ],
)
def test_redact_argv_flag_forms(argv, expected):
    assert redact_argv(argv) == expected


def test_redact_argv_redacts_known_secret_anywhere():
    register_secret(TOKEN)
    assert redact_argv(["env", f"X={TOKEN}", f"pre{TOKEN}post"]) == ["env", f"X={REDACTED}", f"pre{REDACTED}post"]


@pytest.mark.parametrize("name", ["TELEGRAM_BOT_TOKEN", "ACP_TELEGRAM_BOT_TOKEN", "MY_API_SECRET", "DB_PASSWORD"])
def test_redact_argv_redacts_secret_like_env_assignments(name):
    assert redact_argv(["env", f"{name}=abc", "cmd"]) == ["env", f"{name}={REDACTED}", "cmd"]


def test_redact_argv_keeps_plain_assignments():
    assert redact_argv(["env", "PATH=/bin"]) == ["env", "PATH=/bin"]


def test_register_secret_ignores_empty_values():
    register_secret("")
    assert redact_text("hello") == "hello"


def test_redact_text_hides_registered_secret_and_bot_urls():
    register_secret(TOKEN)
    assert TOKEN not in redact_text(f"token {TOKEN}")
    url = "POST https://api.telegram.org/bot987654321:AAAA-bbbbCCCCddddEEEEffffGGGG_hhhh/getMe"
    assert "AAAA" not in redact_text(url)
    assert "/bot" + REDACTED + "/getMe" in redact_text(url)


def _handler_stream() -> tuple[io.StringIO, logging.Logger, logging.Handler]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(RedactingFilter())
    logger = logging.getLogger("test.redaction")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return stream, logger, handler


def test_filter_redacts_message_args_and_traceback():
    register_secret(TOKEN)
    stream, logger, _ = _handler_stream()
    try:
        raise RuntimeError(f"boom {TOKEN}")  # noqa: TRY003, TRY301
    except RuntimeError:
        logger.exception("failed with %s", TOKEN)
    output = stream.getvalue()
    assert TOKEN not in output
    assert "failed with " + REDACTED in output
    assert "RuntimeError" in output


def test_filter_leaves_clean_records_untouched():
    stream, logger, _ = _handler_stream()
    try:
        raise RuntimeError("plain")  # noqa: TRY301
    except RuntimeError:
        logger.exception("clean %d", 3)
    assert "clean 3" in stream.getvalue()
    assert "Traceback" in stream.getvalue()


def test_filter_handles_non_string_message():
    stream, logger, _ = _handler_stream()
    logger.info(42)
    assert stream.getvalue().strip() == "42"


@pytest.mark.parametrize("log_format", ["text", "json"])
def test_configure_logging_installs_redacting_filter_on_handler(log_format):
    register_secret(TOKEN)
    root = logging.getLogger()
    previous_handlers = list(root.handlers)
    previous_level = root.level
    previous_factory = logging.getLogRecordFactory()
    httpx_logger = logging.getLogger("httpx")
    previous_httpx_level = httpx_logger.level
    try:
        configure_logging(level=logging.INFO, log_format=log_format, replace_handlers=False)
        handler = root.handlers[-1]
        assert any(isinstance(f, RedactingFilter) for f in handler.filters)
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "leak %s", (TOKEN,), None)
        assert handler.filter(record)
        assert TOKEN not in record.getMessage()
    finally:
        for h in list(root.handlers):
            if h not in previous_handlers:
                root.removeHandler(h)
                h.close()
        root.setLevel(previous_level)
        httpx_logger.setLevel(previous_httpx_level)
        logging.setLogRecordFactory(previous_factory)


def test_httpx_request_lines_with_bot_url_are_not_emitted_at_info(caplog: pytest.LogCaptureFixture):
    root = logging.getLogger()
    previous_handlers = list(root.handlers)
    previous_level = root.level
    previous_factory = logging.getLogRecordFactory()
    httpx_logger = logging.getLogger("httpx")
    previous_httpx_level = httpx_logger.level
    try:
        configure_logging(level=logging.INFO, log_format="text", replace_handlers=False)
        assert not httpx_logger.isEnabledFor(logging.INFO)
    finally:
        for h in list(root.handlers):
            if h not in previous_handlers:
                root.removeHandler(h)
                h.close()
        root.setLevel(previous_level)
        httpx_logger.setLevel(previous_httpx_level)
        logging.setLogRecordFactory(previous_factory)
