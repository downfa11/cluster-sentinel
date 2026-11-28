from __future__ import annotations

import hmac
import json
import re
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qs

import httpx
import pytest

from sentinel.config import Settings
from sentinel.slack.commerce import register_commerce_actions

_CHANNEL = "C0CKTQTFKUK"
_MESSAGE_TS = "1795705801.642719"
_URL = "http://commerce-api.commerce.svc.cluster.local/api/v1/webhooks/slack/interactions"
_KEY = "local-test-only"


class _BoltApp:
    listener: Callable[..., None]
    pattern: re.Pattern[str] | None = None

    def action(self, pattern: re.Pattern[str]) -> Callable[[Callable[..., None]], None]:
        self.pattern = pattern
        return self.set_listener

    def set_listener(self, listener: Callable[..., None]) -> None:
        self.listener = listener


def _body(action_id: str) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "container": {
            "type": "message",
            "channel_id": _CHANNEL,
            "message_ts": _MESSAGE_TS,
            "is_ephemeral": False,
        },
        "message": {
            "ts": _MESSAGE_TS,
            "blocks": [{"type": "section", "text": {"type": "plain_text", "text": "상품 1개"}}],
        },
        "actions": [{"type": "button", "action_id": action_id, "value": "42"}],
        "response_url": "not-forwarded",
        "trigger_id": "not-forwarded",
        "user": {"id": "not-forwarded"},
    }


def _registered_app() -> _BoltApp:
    app = _BoltApp()
    register_commerce_actions(
        app,
        Settings(
            commerce_slack_interaction_url=_URL,
            commerce_slack_interaction_channel=_CHANNEL,
            commerce_slack_interaction_key=_KEY,
        ),
    )
    return app


@pytest.mark.parametrize("action_id", ["generation_expand", "generation_collapse"])
def test_updates_original_message_with_signed_commerce_content(
    monkeypatch: pytest.MonkeyPatch, action_id: str
) -> None:
    app = _registered_app()
    order: list[str] = []
    client = Mock()
    client.chat_update.side_effect = lambda **_: order.append("update")
    blocks = [*_body(action_id)["message"]["blocks"], {"type": "actions"}]
    if action_id == "generation_expand":
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "- id: 42, url=https://shop.test"},
            }
        )

    def post(endpoint: str, *, content: bytes, headers: dict[str, str], **kwargs: Any) -> Any:
        order.append("forward")
        assert endpoint == _URL
        assert kwargs == {"timeout": 3.0, "trust_env": False}
        timestamp = headers["X-Slack-Request-Timestamp"]
        signed = f"v0:{timestamp}:".encode() + content
        assert (
            headers["X-Slack-Signature"]
            == f"v0={hmac.digest(_KEY.encode(), signed, 'sha256').hex()}"
        )
        payload = json.loads(parse_qs(content.decode())["payload"][0])
        assert payload["container"]["message_ts"] == _MESSAGE_TS
        assert payload["actions"] == [{"type": "button", "action_id": action_id, "value": "42"}]
        assert set(payload) == {"type", "container", "message", "actions"}
        assert payload["message"]["blocks"] == _body(action_id)["message"]["blocks"]
        return httpx.Response(
            200,
            json={"channel": _CHANNEL, "ts": _MESSAGE_TS, "text": "상품 1개", "blocks": blocks},
        )

    monkeypatch.setattr("sentinel.slack.commerce.httpx.post", post)
    assert app.pattern is not None
    assert app.pattern.fullmatch(action_id)
    assert not app.pattern.fullmatch("another_button")
    app.listener(lambda: order.append("ack"), _body(action_id), client)
    assert order == ["ack", "forward", "update"]
    client.chat_update.assert_called_once_with(
        channel=_CHANNEL, ts=_MESSAGE_TS, text="상품 1개", blocks=blocks
    )


@pytest.mark.parametrize("invalid", ["channel", "action", "ephemeral", "message_ts"])
def test_acknowledges_invalid_actions_without_forwarding(
    monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    app = _registered_app()
    body = _body("generation_expand")
    if invalid == "channel":
        body["container"]["channel_id"] = "COTHER"
    elif invalid == "action":
        body["actions"][0]["action_id"] = "another_button"
    elif invalid == "ephemeral":
        body["container"]["is_ephemeral"] = True
    else:
        body["message"]["ts"] = "123.123456"
    order: list[str] = []
    monkeypatch.setattr("sentinel.slack.commerce.httpx.post", lambda *a, **k: order.append("post"))
    client = Mock()
    app.listener(lambda: order.append("ack"), body, client)
    assert order == ["ack"]
    client.chat_update.assert_not_called()


def test_rejects_update_for_a_different_message(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _registered_app()
    client = Mock()
    monkeypatch.setattr(
        "sentinel.slack.commerce.httpx.post",
        lambda *a, **k: httpx.Response(
            200,
            json={"channel": _CHANNEL, "ts": "123.123456", "text": "상품 1개", "blocks": [{}, {}]},
        ),
    )
    app.listener(lambda: None, _body("generation_expand"), client)
    client.chat_update.assert_not_called()


def test_no_handler_is_registered_without_relay_key() -> None:
    app = _BoltApp()
    register_commerce_actions(
        app,
        Settings(
            commerce_slack_interaction_url=_URL,
            commerce_slack_interaction_channel=_CHANNEL,
            commerce_slack_interaction_key=None,
        ),
    )
    assert app.pattern is None
