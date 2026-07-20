import logging

from scripts.run_bot import SecretRedactionFilter


def test_bot_token_is_redacted_from_log_message() -> None:
    token = "123456:secret-token"
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=f"request https://api.telegram.org/bot{token}/getMe",
        args=(),
        exc_info=None,
    )

    assert SecretRedactionFilter(token).filter(record) is True
    assert token not in record.getMessage()
    assert "[REDACTED]" in record.getMessage()
