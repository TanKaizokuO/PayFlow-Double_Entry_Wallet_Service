import json
import logging

import pytest

from payflow.core.logging import configure_logging, get_logger, redact

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"


def test_sensitive_keys_are_dropped_at_any_depth() -> None:
    event = redact(
        None,
        "info",
        {
            "event": "x",
            "password": "p",
            "Authorization": "Bearer y",
            "nested": [{"refresh_token": "t", "client_secret": "s", "kept": 1}],
        },
    )
    assert event == {"event": "x", "nested": [{"kept": 1}]}


def test_emails_and_tokens_are_masked_inside_strings() -> None:
    event = redact(None, "info", {"event": f"alice@payflow.dev sent {JWT}"})
    assert event["event"] == "a***@p***.dev sent [redacted]"


def test_secrets_never_reach_the_output(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", json_logs=True)
    get_logger("test").info(
        "login", email="alice@payflow.dev", password="hunter2", access_token=JWT
    )
    # Standard library loggers go through the same redaction.
    logging.getLogger("third.party").warning("token %s for bob@payflow.dev", JWT)
    try:
        raise ValueError("bad row for carol@payflow.dev")
    except ValueError:
        get_logger("test").exception("failed")

    output = capsys.readouterr().out
    for secret in ("hunter2", JWT, "alice@", "bob@", "carol@"):
        assert secret not in output
    first = json.loads(output.splitlines()[0])
    assert first["event"] == "login"
    assert first["email"] == "a***@p***.dev"
