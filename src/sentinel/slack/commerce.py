from __future__ import annotations

import hmac
import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from sentinel.config import Settings

_ACTION_IDS = re.compile(r"\Ageneration_(?:expand|collapse)\Z")
_TIMESTAMP = re.compile(r"[0-9]{1,16}\.[0-9]{6}")
_RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
_LOG = logging.getLogger(__name__)


def register_commerce_actions(app: Any, settings: Settings) -> None:
    endpoint = settings.commerce_slack_interaction_url
    channel_id = settings.commerce_slack_interaction_channel
    signing_key = settings.commerce_slack_interaction_key
    if not endpoint or not channel_id or not signing_key:
        return

    def relay_action(ack: Callable[[], None], body: dict[str, Any], client: WebClient) -> None:
        ack()
        payload = _commerce_payload(body, channel_id)
        if payload is None:
            return
        update = _request_message_update(endpoint, signing_key, payload)
        if update is None:
            return
        try:
            client.chat_update(
                channel=channel_id,
                ts=payload["container"]["message_ts"],
                text=update["text"],
                blocks=update["blocks"],
            )
        except (SlackApiError, OSError) as exc:
            _LOG.warning("Commerce Slack message could not be updated (%s)", type(exc).__name__)

    app.action(_ACTION_IDS)(relay_action)


def _commerce_payload(body: dict[str, Any], channel_id: str) -> dict[str, Any] | None:
    if body.get("type") != "block_actions":
        return None
    target, message, actions = body.get("container"), body.get("message"), body.get("actions")
    if not isinstance(target, dict) or not isinstance(message, dict):
        return None
    if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
        return None
    action = actions[0]
    if action.get("type") != "button" or not _matches(_ACTION_IDS, action.get("action_id")):
        return None
    if not _matches(_RUN_ID, action.get("value")):
        return None
    ts = target.get("message_ts")
    if (
        target.get("type") != "message"
        or target.get("is_ephemeral")
        or target.get("channel_id") != channel_id
        or not _matches(_TIMESTAMP, ts)
        or message.get("ts") != ts
    ):
        return None
    blocks = message.get("blocks")
    if not isinstance(blocks, list) or not blocks or not isinstance(blocks[0], dict):
        return None
    summary = blocks[0].get("text")
    if blocks[0].get("type") != "section" or not isinstance(summary, dict):
        return None
    text = summary.get("text")
    if (
        summary.get("type") != "plain_text"
        or not isinstance(text, str)
        or not 1 <= len(text) <= 3000
    ):
        return None
    return {
        "type": "block_actions",
        "container": {"type": "message", "channel_id": channel_id, "message_ts": ts},
        "message": {"blocks": [{"type": "section", "text": {"type": "plain_text", "text": text}}]},
        "actions": [{"type": "button", "action_id": action["action_id"], "value": action["value"]}],
    }


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _request_message_update(
    endpoint: str, signing_key: str, payload: dict[str, Any]
) -> dict[str, Any] | None:
    data = urlencode({"payload": json.dumps(payload, separators=(",", ":"))}).encode()
    timestamp = str(int(time.time()))
    signature = hmac.digest(signing_key.encode(), f"v0:{timestamp}:".encode() + data, "sha256")
    try:
        response = httpx.post(
            endpoint,
            content=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Slack-Request-Timestamp": timestamp,
                "X-Slack-Signature": f"v0={signature.hex()}",
            },
            timeout=3.0,
            trust_env=False,
        )
    except httpx.RequestError as exc:
        _LOG.warning("Commerce Slack interaction could not be forwarded (%s)", type(exc).__name__)
        return None
    if response.status_code != 200:
        _LOG.warning("Commerce Slack interaction returned status %d", response.status_code)
        return None
    try:
        update = response.json()
    except ValueError:
        _LOG.warning("Commerce Slack interaction returned invalid JSON")
        return None
    target = payload["container"]
    if (
        not isinstance(update, dict)
        or update.get("channel") != target["channel_id"]
        or update.get("ts") != target["message_ts"]
        or not isinstance(update.get("text"), str)
        or not isinstance(update.get("blocks"), list)
        or not 2 <= len(update["blocks"]) <= 50
    ):
        _LOG.warning("Commerce Slack interaction returned an invalid message update")
        return None
    return update
